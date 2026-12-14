"""MaaFramework-powered recognition engine and save_draw debug recorder."""

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
import threading
import time
from typing import Any

import cv2
from maa.context import Context
from maa.controller import CustomController, Win32Controller
from maa.custom_action import CustomAction
from maa.define import MaaWin32InputMethodEnum, MaaWin32ScreencapMethodEnum, RecognitionDetail
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit
import numpy as np

from .config import BUNDLE_DIR, BridgeConfig, FACTIONS, FROZEN, ROOT_DIR
from .maa_setup import ensure_maa_resources
from .state_machine import DirectorSnapshot, Observation

DEBUG_ROOT = ROOT_DIR / "debug"
SAVE_DRAW_DIR = DEBUG_ROOT / "save_draw"
PINNED_DIR = DEBUG_ROOT / "pinned"
VISION_DIR = DEBUG_ROOT / "vision"

_FACTION_ALIASES = {
    "乌萨斯": ("乌萨斯", "乌萨"),
    "炎": ("炎",),
    "维多利亚": ("维多利亚", "维多利"),
    "莱塔尼亚": ("莱塔尼亚", "莱塔尼"),
    "萨尔贡": ("萨尔贡", "萨尔"),
    "卡西米尔": ("卡西米尔", "卡西米"),
    "谢拉格": ("谢拉格", "谢拉"),
    "叙拉古": ("叙拉古", "叙拉"),
    "伊比利亚": ("伊比利亚", "伊比利"),
    "阿戈尔": ("阿戈尔", "阿戈"),
}

_ROMAN_UNI = {
    "Ⅰ": "I", "Ⅱ": "II", "Ⅲ": "III", "Ⅳ": "IV", "Ⅴ": "V", "Ⅵ": "VI",
    "ⅰ": "I", "ⅱ": "II", "ⅲ": "III", "ⅳ": "IV", "ⅴ": "V", "ⅵ": "VI",
}
_ROMAN_VAL = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6}
_GRAY_TPL_CACHE: dict[int, np.ndarray] = {}


def _load_gray_lv_template(lv: int) -> np.ndarray | None:
    if lv in _GRAY_TPL_CACHE:
        return _GRAY_TPL_CACHE[lv]
    p = BUNDLE_DIR / "maa_resource" / "image" / f"lv_{lv}.png"
    if not p.is_file():
        return None
    img = imread_unicode(p)
    if img is None:
        return None
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    _GRAY_TPL_CACHE[lv] = gray
    return gray


_PEACEFUL_OVERLAY_KEYWORDS = (
    "确认本局", "本局信息", "选择策略", "自选编队", "确定自选",
    "悬赏", "决策", "选定", "奖励", "增援", "补给", "特质", "装备", "协议选择",
)
_IN_MATCH_HUD_KEYWORDS = ("终极模拟", "绝境模拟", "规程等级")


def parse_enemy_text(text: str, mode: str) -> tuple[int | None, int | None]:
    """Parse enemy counter text like '0/8', '104/105', 'r79/97', or '105/1052'.
    Rejects text containing Chinese characters or 2+ ASCII letters (e.g. '2/3选择策略')."""
    t = text.strip()
    if re.search(r"[\u4e00-\u9fff]|[A-Za-z]{2,}", t):
        return None, None
    m_slash = re.search(r"(\d{1,3})\s*[/|\\]\s*(\d{1,4})", t)
    if m_slash:
        a = int(m_slash.group(1))
        sb = m_slash.group(2)
        b = int(sb)
        if b > 200 and len(sb) >= 4 and a <= int(sb[:3]) <= 250:
            b = int(sb[:3])
        if 0 < b <= 250 and a <= b:
            if mode == "ocr_total_slash":
                return b, b
            if mode == "ocr_remaining_slash":
                return max(0, b - a), b
            return a, b

    m_digits = re.search(r"^(\d+)$", t)
    if m_digits:
        d = m_digits.group(1)
        if len(d) == 3 and d[1] == "1" and int(d[0]) <= int(d[2]) and int(d[2]) > 0:
            a, b = int(d[0]), int(d[2])
            if mode == "ocr_total_slash":
                return b, b
            if mode == "ocr_remaining_slash":
                return max(0, b - a), b
            return a, b
        val = int(d)
        if mode == "ocr_number" and 0 <= val <= 100:
            return val, None
    return None, None

_SCREENCAP_MAP = {
    "FramePool": MaaWin32ScreencapMethodEnum.FramePool,
    "DXGI_DesktopDup": MaaWin32ScreencapMethodEnum.DXGI_DesktopDup,
    "GDI": MaaWin32ScreencapMethodEnum.GDI,
    "PrintWindow": MaaWin32ScreencapMethodEnum.PrintWindow,
    "Background": MaaWin32ScreencapMethodEnum.Background,
}


def imread_unicode(path: Path) -> np.ndarray | None:
    try:
        data = np.fromfile(str(path), dtype=np.uint8)
        if data.size == 0:
            return None
        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except Exception:
        return None


def imwrite_unicode(path: Path, img: np.ndarray) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        ok, buf = cv2.imencode(".png", img)
        if not ok:
            return False
        buf.tofile(str(path))
        return True
    except Exception:
        return False


def parse_roman(text: str) -> int | None:
    t = "".join(_ROMAN_UNI.get(ch, ch) for ch in text.strip())
    t = t.upper().replace(" ", "").replace("LEVEL", "").replace("LV", "")
    for ch in "L|1!ı]":
        t = t.replace(ch, "I")
    if not t or any(ch not in "IV" for ch in t):
        return None
    return _ROMAN_VAL.get(t)


def _scale_roi(roi: list[int], sx: float, sy: float) -> list[int]:
    return [
        max(0, int(round(roi[0] * sx))),
        max(0, int(round(roi[1] * sy))),
        max(1, int(round(roi[2] * sx))),
        max(1, int(round(roi[3] * sy))),
    ]


def _detail_to_dict(name: str, roi: list[int], detail: RecognitionDetail | None) -> dict[str, Any]:
    if detail is None:
        return {"name": name, "roi": roi, "hit": False, "results": []}
    results = []
    for item in (detail.all_results or []):
        entry: dict[str, Any] = {"box": list(item.box)}
        if hasattr(item, "text"):
            entry["text"] = item.text
        if hasattr(item, "score"):
            entry["score"] = round(float(item.score), 4)
        results.append(entry)
    return {
        "name": name,
        "roi": roi,
        "hit": bool(detail.hit),
        "box": list(detail.box) if detail.box else None,
        "results": results,
    }


@dataclass
class RecognitionReport:
    observation: Observation
    image: np.ndarray
    capture_method: str
    mean_luma: float
    is_black_frame: bool
    elapsed_ms: float
    nodes: dict[str, dict[str, Any]] = field(default_factory=dict)
    hp_boxes: list[list[int]] = field(default_factory=list)


class _MemoryController(CustomController):
    """Feeds an in-memory BGR ndarray into MaaFramework for offline/PNG inspection."""

    def __init__(self, img: np.ndarray):
        super().__init__()
        self.img = img

    def connect(self) -> bool:
        return True

    def request_uuid(self) -> str:
        return "memory-frame"

    def screencap(self) -> np.ndarray:
        return self.img


class _InspectFrameAction(CustomAction):
    """Runs all Stronghold recognition nodes on the exact same captured frame."""

    def __init__(self, owner: "MaaStrongholdRecognizer"):
        super().__init__()
        self.owner = owner

    def run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        t0 = time.perf_counter()
        img = context.tasker.controller.cached_image
        cfg = self.owner._active_cfg
        h, w = img.shape[:2]
        sx, sy = w / 1280.0, h / 720.0
        mean_luma = float(img.mean()) if img.size else 0.0
        is_black = mean_luma < 8.0
        nodes: dict[str, dict[str, Any]] = {}
        hp_boxes: list[list[int]] = []

        def run_ocr(node_name: str, reg_key: str) -> tuple[dict, list[dict]]:
            roi = _scale_roi(cfg.regions[reg_key], sx, sy)
            det = context.run_recognition(
                node_name, img, {node_name: {"recognition": "OCR", "roi": roi}}
            )
            d = _detail_to_dict(node_name, roi, det)
            nodes[node_name] = d
            return d, d["results"]

        # 1. Round & Prep markers (evaluate banner/ready before bare-digit fallback)
        _d_round, round_res = run_ocr("RecRound", "round")
        _d_ban, ban_res = run_ocr("RecPrepBanner", "phase_banner")
        _d_rdy, rdy_res = run_ocr("RecPrepReady", "ready_btn")
        banner_hit = any(
            any(tok in r.get("text", "") for tok in ("休息", "准备", "休"))
            for r in ban_res
        )
        ready_hit = any(
            ("就绪" in r.get("text", "") or "准备就绪" in r.get("text", ""))
            and "取消" not in r.get("text", "")
            for r in rdy_res
        )
        has_round_label = any(
            ("回" in r.get("text", "") or "合" in r.get("text", ""))
            for r in round_res
        )

        round_num = None
        if has_round_label or ready_hit or banner_hit:
            for r in round_res:
                m = re.search(r"(?:回合\s*)?(\d{1,2})", r.get("text", ""))
                if m:
                    val = int(m.group(1))
                    if 1 <= val <= 15:
                        round_num = val
                        break
            if round_num is None:
                roi_r = _scale_roi([485, 21, 33, 31], sx, sy)
                x0, y0, rw, rh = roi_r
                sub = img[y0 : y0 + rh, x0 : x0 + rw]
                if sub.size > 0:
                    g = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)
                    _, bw = cv2.threshold(g, 120, 255, cv2.THRESH_BINARY_INV)
                    big = cv2.cvtColor(cv2.resize(bw, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC), cv2.COLOR_GRAY2BGR)
                    det_r = context.run_recognition(
                        "RecRound", big, {"RecRound": {"recognition": "OCR", "roi": [0, 0, big.shape[1], big.shape[0]], "only_rec": True}}
                    )
                    d_r = _detail_to_dict("RecRound", roi_r, det_r)
                    for r in d_r["results"]:
                        m = re.search(r"(\d{1,2})", r.get("text", ""))
                        if m:
                            val = int(m.group(1))
                            if 1 <= val <= 15:
                                round_num = val
                                nodes["RecRound"] = d_r
                                break

        shop_level = None
        factions = None
        enemy_count = None
        boss_detected = False

        if ready_hit:
            phase = "prep"
            in_match = True
        else:
            enemy_box_cx = None
            if cfg.enemy_mode == "red_hp_bars":
                roi = _scale_roi(cfg.regions["battlefield"], sx, sy)
                x0, y0, rw, rh = roi
                sub = img[y0 : y0 + rh, x0 : x0 + rw]
                if sub.size > 0:
                    hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
                    m1 = cv2.inRange(hsv, (0, 130, 120), (10, 255, 255))
                    m2 = cv2.inRange(hsv, (170, 130, 120), (180, 255, 255))
                    mask = cv2.morphologyEx(
                        cv2.bitwise_or(m1, m2),
                        cv2.MORPH_CLOSE,
                        cv2.getStructuringElement(cv2.MORPH_RECT, (5, 2)),
                    )
                    n, _lab, stats, _cents = cv2.connectedComponentsWithStats(mask)
                    for i in range(1, n):
                        bw = int(stats[i, cv2.CC_STAT_WIDTH])
                        bh = int(stats[i, cv2.CC_STAT_HEIGHT])
                        if 12 * sx <= bw <= 80 * sx and 2 * sy <= bh <= 12 * sy and bw / max(1, bh) >= 2.0:
                            hp_boxes.append(
                                [x0 + int(stats[i, cv2.CC_STAT_LEFT]), y0 + int(stats[i, cv2.CC_STAT_TOP]), bw, bh]
                            )
                    if hp_boxes:
                        enemy_count = len(hp_boxes)
            else:
                _d_en, en_res = run_ocr("RecEnemyCount", "enemy_count")
                for r in en_res:
                    if has_round_label and r["box"][0] < 540 * sx:
                        continue
                    metric, _total = parse_enemy_text(r.get("text", ""), cfg.enemy_mode)
                    if metric is not None:
                        enemy_count = metric
                        bx, _by, bw, _bh = r["box"]
                        enemy_box_cx = bx + bw / 2.0
                        break

            if enemy_count is not None:
                in_match = True
                phase = "battle"
                boss_detected = (not has_round_label) and (enemy_box_cx is not None and enemy_box_cx < 585 * sx)
            else:
                en_texts = [r.get("text", "") for r in nodes.get("RecEnemyCount", {}).get("results", [])]
                ov_roi = _scale_roi(cfg.regions.get("overlay_title", [140, 15, 520, 75]), sx, sy)
                det_ov = context.run_recognition(
                    "RecOverlayTitle", img, {"RecOverlayTitle": {"recognition": "OCR", "roi": ov_roi}}
                )
                d_ov = _detail_to_dict("RecOverlayTitle", ov_roi, det_ov)
                nodes["RecOverlayTitle"] = d_ov
                ov_texts = [r.get("text", "") for r in d_ov["results"]]

                peaceful_hit = any(
                    any(tok in t for tok in _PEACEFUL_OVERLAY_KEYWORDS)
                    for t in (en_texts + ov_texts)
                )
                hud_hit = any(
                    any(tok in t for tok in _IN_MATCH_HUD_KEYWORDS)
                    for t in (en_texts + ov_texts)
                )
                if peaceful_hit or hud_hit:
                    obs = Observation(
                        timestamp=time.monotonic(),
                        in_match=True,
                        phase="prep" if peaceful_hit else None,
                        ready_visible=False,
                        source="maafw_prematch" if peaceful_hit else "maafw_hud",
                    )
                    self.owner._last_report = RecognitionReport(
                        observation=obs,
                        image=img,
                        capture_method=self.owner._active_method,
                        mean_luma=mean_luma,
                        is_black_frame=is_black,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        nodes=nodes,
                    )
                    return CustomAction.RunResult(success=True)
                if banner_hit or round_num is not None:
                    in_match = True
                    phase = "ready_wait"
                else:
                    lobby_hit = any(
                        any(tok in r.get("text", "") for tok in ("S.W.E.E.P", "报告", "物资调配"))
                        for r in rdy_res
                    ) or any(
                        any(tok in t for tok in ("成就统计", "协议数据库", "TERMINAL", "终端"))
                        for t in ov_texts
                    )
                    obs = Observation(
                        timestamp=time.monotonic(),
                        in_match=False,
                        phase="lobby" if lobby_hit else None,
                        source="maafw_lobby" if lobby_hit else "maafw",
                    )
                    self.owner._last_report = RecognitionReport(
                        observation=obs,
                        image=img,
                        capture_method=self.owner._active_method,
                        mean_luma=mean_luma,
                        is_black_frame=is_black,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        nodes=nodes,
                    )
                    return CustomAction.RunResult(success=True)

        if phase == "prep":
            # 2. Shop level (grayscale template match works even when button is greyscale)
            _d_upg, upg_res = run_ocr("RecUpgradeText", "upgrade_area")
            ux = uy = None
            for r in upg_res:
                txt = r.get("text", "")
                if "满级" in txt or "MAX" in txt.upper():
                    shop_level = 6
                    break
                if "升级" in txt:
                    bx, by, bw, bh = r["box"]
                    ux, uy = bx + bw / 2.0, by + bh / 2.0
                    break
            if shop_level is None:
                if ux is not None and uy is not None:
                    ref_ux, ref_uy = ux / sx, uy / sy
                    lv_roi = _scale_roi(
                        [int(ref_ux - 28 - 40), int(ref_uy - 86 - 30), 56 + 80, 42 + 60],
                        sx,
                        sy,
                    )
                else:
                    lv_roi = _scale_roi([140, 530, 260, 115], sx, sy)

                lx0, ly0, lrw, lrh = lv_roi
                area_bgr = img[ly0 : min(h, ly0 + lrh), lx0 : min(w, lx0 + lrw)]
                gray_scores: dict[str, float] = {}
                if area_bgr.size > 0:
                    area_gray = cv2.cvtColor(area_bgr, cv2.COLOR_BGR2GRAY)
                    gray_hits = []
                    for lv in range(1, 6):
                        gtpl = _load_gray_lv_template(lv)
                        if gtpl is None:
                            continue
                        if abs(sx - 1.0) > 1e-2 or abs(sy - 1.0) > 1e-2:
                            gtpl = cv2.resize(
                                gtpl,
                                (max(1, int(round(gtpl.shape[1] * sx))), max(1, int(round(gtpl.shape[0] * sy)))),
                                interpolation=cv2.INTER_AREA,
                            )
                        if gtpl.shape[0] > area_gray.shape[0] or gtpl.shape[1] > area_gray.shape[1]:
                            continue
                        sc = float(cv2.matchTemplate(area_gray, gtpl, cv2.TM_CCOEFF_NORMED).max())
                        gray_scores[f"lv_{lv}"] = round(sc, 4)
                        if sc >= 0.82:
                            gray_hits.append((sc, gtpl.shape[1], lv))
                    if gray_hits:
                        best_sc = max(x[0] for x in gray_hits)
                        near = [x for x in gray_hits if x[0] >= best_sc - 0.06]
                        shop_level = max(near, key=lambda x: x[1])[2]
                nodes["RecShopGray"] = {"name": "RecShopGray", "roi": lv_roi, "hit": shop_level is not None, "scores": gray_scores, "results": []}

                if shop_level is None:
                    best_lv = None
                    best_score = 0.0
                    for lv in range(1, 6):
                        node_name = f"RecShopLv{lv}"
                        det = context.run_recognition(
                            node_name, img, {node_name: {"roi": lv_roi}}
                        )
                        if det is not None:
                            d = _detail_to_dict(node_name, lv_roi, det)
                            nodes[node_name] = d
                            if det.hit and d["results"]:
                                sc = max(x.get("score", 0.0) for x in d["results"])
                                if sc > best_score:
                                    best_score = sc
                                    best_lv = lv
                    if best_lv is not None:
                        shop_level = best_lv
                    else:
                        det = context.run_recognition(
                            "RecShopRoman",
                            img,
                            {"RecShopRoman": {"recognition": "OCR", "roi": lv_roi}},
                        )
                        d = _detail_to_dict("RecShopRoman", lv_roi, det)
                        nodes["RecShopRoman"] = d
                        for r in d["results"]:
                            if "0" in r.get("text", ""):
                                continue
                            v = parse_roman(r.get("text", ""))
                            if v:
                                shop_level = v
                                break

            # 3. Top horizontal synergy bar: 2x upscaled OCR + HSV lit detection
            fac_roi = _scale_roi(cfg.regions["factions"], sx, sy)
            fx0, fy0, frw, frh = fac_roi
            fac_crop = img[fy0 : min(h, fy0 + frh), fx0 : min(w, fx0 + frw)]
            fac_res: list[dict] = []
            if fac_crop.size > 0:
                fac_big = cv2.resize(fac_crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
                det_f = context.run_recognition(
                    "RecFactions",
                    fac_big,
                    {"RecFactions": {"recognition": "OCR", "roi": [0, 0, fac_big.shape[1], fac_big.shape[0]]}},
                )
                d_f = _detail_to_dict("RecFactions", fac_roi, det_f)
                for r in d_f["results"]:
                    bx, by, bw, bh = r["box"]
                    r["box"] = [
                        int(round(fx0 + bx / 2.0)),
                        int(round(fy0 + by / 2.0)),
                        max(1, int(round(bw / 2.0))),
                        max(1, int(round(bh / 2.0))),
                    ]
                fac_res = d_f["results"]
                nodes["RecFactions"] = d_f
            else:
                nodes["RecFactions"] = {"name": "RecFactions", "roi": fac_roi, "hit": False, "results": []}

            factions = {}
            factions_detail = []
            for r in fac_res:
                txt = r.get("text", "")
                bx, by, bw, bh = r["box"]
                cx, cy = bx + bw / 2.0, by + bh / 2.0
                matched = None
                for f in FACTIONS:
                    if any(alias in txt for alias in _FACTION_ALIASES[f]):
                        matched = f
                        break
                if not matched:
                    continue
                ix0 = max(0, int(round(cx - 24 * sx)))
                iy0 = max(0, int(round(cy - 66 * sy)))
                ix1 = min(w, int(round(cx + 24 * sx)))
                iy1 = min(h, int(round(cy - 18 * sy)))
                patch = img[iy0:iy1, ix0:ix1]
                mean_v = 0.0
                bright_ratio = 0.0
                is_lit = False
                if patch.size > 0:
                    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
                    mean_v = float(hsv[:, :, 2].mean())
                    bright_ratio = float((hsv[:, :, 2] > 130).mean())
                    is_lit = (bright_ratio >= 0.22) or (mean_v >= 98.0)
                tier = 0
                if is_lit:
                    tier = 1
                    px0 = max(0, int(round(cx - 18 * sx)))
                    py0 = max(0, int(round(cy - 78 * sy)))
                    px1 = min(w, int(round(cx + 18 * sx)))
                    py1 = min(h, int(round(cy - 54 * sy)))
                    pip = img[py0:py1, px0:px1]
                    if pip.size > 0:
                        pip_big = cv2.resize(pip, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
                        det_p = context.run_recognition(
                            "RecShopRoman",
                            pip_big,
                            {"RecShopRoman": {"recognition": "OCR", "roi": [0, 0, pip_big.shape[1], pip_big.shape[0]], "only_rec": True}},
                        )
                        if det_p and det_p.all_results:
                            for pr in det_p.all_results:
                                tv = parse_roman(getattr(pr, "text", ""))
                                if tv:
                                    tier = tv
                                    break
                    factions[matched] = tier
                factions_detail.append({
                    "faction": matched,
                    "icon_box": [ix0, iy0, max(1, ix1 - ix0), max(1, iy1 - iy0)],
                    "mean_v": round(mean_v, 1),
                    "bright_ratio": round(bright_ratio, 3),
                    "is_lit": is_lit,
                    "tier": tier,
                })
            nodes["RecFactions"]["factions_detail"] = factions_detail

        else:
            # 4. Battle enemies
            if cfg.enemy_mode == "red_hp_bars":
                roi = _scale_roi(cfg.regions["battlefield"], sx, sy)
                x0, y0, rw, rh = roi
                sub = img[y0 : y0 + rh, x0 : x0 + rw]
                if sub.size > 0:
                    hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
                    m1 = cv2.inRange(hsv, (0, 130, 120), (10, 255, 255))
                    m2 = cv2.inRange(hsv, (170, 130, 120), (180, 255, 255))
                    mask = cv2.morphologyEx(
                        cv2.bitwise_or(m1, m2),
                        cv2.MORPH_CLOSE,
                        cv2.getStructuringElement(cv2.MORPH_RECT, (5, 2)),
                    )
                    n, _lab, stats, _cents = cv2.connectedComponentsWithStats(mask)
                    for i in range(1, n):
                        bw = int(stats[i, cv2.CC_STAT_WIDTH])
                        bh = int(stats[i, cv2.CC_STAT_HEIGHT])
                        if 12 * sx <= bw <= 80 * sx and 2 * sy <= bh <= 12 * sy and bw / max(1, bh) >= 2.0:
                            hp_boxes.append(
                                [x0 + int(stats[i, cv2.CC_STAT_LEFT]), y0 + int(stats[i, cv2.CC_STAT_TOP]), bw, bh]
                            )
                    enemy_count = len(hp_boxes)
            else:
                _d_en, en_res = run_ocr("RecEnemyCount", "enemy_count")
                for r in en_res:
                    if has_round_label and r["box"][0] < 540 * sx:
                        continue
                    metric, _total = parse_enemy_text(r.get("text", ""), cfg.enemy_mode)
                    if metric is not None:
                        enemy_count = metric
                        break

        obs = Observation(
            timestamp=time.monotonic(),
            in_match=in_match,
            phase=phase,
            round_num=round_num,
            shop_level=shop_level,
            factions=factions,
            enemy_count=enemy_count,
            source="maafw",
            ready_visible=ready_hit,
            boss_detected=boss_detected,
        )
        self.owner._last_report = RecognitionReport(
            observation=obs,
            image=img,
            capture_method=self.owner._active_method,
            mean_luma=mean_luma,
            is_black_frame=is_black,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            nodes=nodes,
            hp_boxes=hp_boxes,
        )
        return CustomAction.RunResult(success=True)


class DebugDrawRecorder:
    """Writes save_draw annotated PNGs, clean raw PNGs, and trace.jsonl."""

    def __init__(self, max_frames: int = 120):
        self.max_frames = max(10, int(max_frames))
        SAVE_DRAW_DIR.mkdir(parents=True, exist_ok=True)
        PINNED_DIR.mkdir(parents=True, exist_ok=True)
        VISION_DIR.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def render_annotated(
        report: RecognitionReport,
        snap: DirectorSnapshot | None = None,
        actions: list[dict] | None = None,
    ) -> np.ndarray:
        vis = report.image.copy()
        h, w = vis.shape[:2]

        # Top diagnostic strip
        cv2.rectangle(vis, (0, 0), (w, 34), (14, 24, 36), -1)
        top_txt = (
            f"MaaFW [{report.capture_method}]  {w}x{h}  luma={report.mean_luma:.1f}  "
            f"ocr={report.elapsed_ms:.0f}ms"
        )
        cv2.putText(vis, top_txt, (10, 23), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (230, 189, 120), 2)
        if report.is_black_frame:
            cv2.putText(
                vis,
                "BLACK SCREEN DETECTED",
                (w - 310, 24),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.7,
                (60, 60, 255),
                2,
            )

        # ROI & detection boxes
        for node_name, nd in report.nodes.items():
            rx, ry, rw, rh = nd["roi"]
            hit = nd["hit"]
            col = (120, 230, 140) if hit else (100, 140, 230)
            cv2.rectangle(vis, (rx, ry), (rx + rw, ry + rh), col, 2)
            cv2.putText(
                vis,
                f"{node_name} [{'HIT' if hit else 'MISS'}]",
                (rx + 2, max(48, ry - 4)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.45,
                col,
                1,
            )
            for res in nd.get("results", []):
                bx, by, bw, bh = res["box"]
                cv2.rectangle(vis, (bx, by), (bx + bw, by + bh), (0, 220, 255), 1)
                lbl = res.get("text", "")
                if "score" in res:
                    lbl = f"{lbl} ({res['score']:.2f})".strip()
                if lbl:
                    cv2.putText(
                        vis,
                        lbl[:24],
                        (bx, max(48, by - 2)),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.4,
                        (0, 220, 255),
                        1,
                    )

        for bx, by, bw, bh in report.hp_boxes:
            cv2.rectangle(vis, (bx, by), (bx + bw, by + bh), (60, 80, 255), 2)

        for fd in report.nodes.get("RecFactions", {}).get("factions_detail", []):
            ix, iy, iw, ih = fd["icon_box"]
            col = (0, 215, 255) if fd["is_lit"] else (120, 120, 120)
            cv2.rectangle(vis, (ix, iy), (ix + iw, iy + ih), col, 2 if fd["is_lit"] else 1)
            if fd["is_lit"]:
                cv2.putText(vis, f"LIT:{fd['tier']}", (ix, max(48, iy - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, col, 2)

        # Bottom state strip
        cv2.rectangle(vis, (0, h - 32), (w, h), (14, 24, 36), -1)
        obs = report.observation
        bot_txt = (
            f"obs: match={obs.in_match} phase={obs.phase} r={obs.round_num} "
            f"shop={obs.shop_level} enemy={obs.enemy_count}"
        )
        if snap is not None:
            bot_txt += (
                f" | dir: civ={snap.current_civ} age={snap.current_age} "
                f"layer={snap.current_layer} int={int(snap.current_intensity)}"
            )
        if actions:
            bot_txt += f" | acts={len(actions)}"
        cv2.putText(vis, bot_txt, (10, h - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (133, 213, 189), 1)
        return vis

    def save(
        self,
        report: RecognitionReport,
        snap: DirectorSnapshot | None = None,
        actions: list[dict] | None = None,
        pin: bool = False,
    ) -> dict[str, str]:
        ts = time.strftime("%Y%m%d_%H%M%S") + f"_{int((time.time() % 1) * 1000):03d}"
        vis = self.render_annotated(report, snap, actions)

        raw_path = SAVE_DRAW_DIR / f"{ts}_raw.png"
        draw_path = SAVE_DRAW_DIR / f"{ts}_draw.png"
        imwrite_unicode(raw_path, report.image)
        imwrite_unicode(draw_path, vis)
        imwrite_unicode(SAVE_DRAW_DIR / "latest_raw.png", report.image)
        imwrite_unicode(SAVE_DRAW_DIR / "latest_draw.png", vis)

        if pin:
            imwrite_unicode(PINNED_DIR / f"{ts}_raw.png", report.image)
            imwrite_unicode(PINNED_DIR / f"{ts}_draw.png", vis)

        meta = {
            "timestamp": ts,
            "capture_method": report.capture_method,
            "resolution": [int(report.image.shape[1]), int(report.image.shape[0])],
            "mean_luma": round(report.mean_luma, 2),
            "is_black_frame": report.is_black_frame,
            "elapsed_ms": round(report.elapsed_ms, 1),
            "observation": asdict(report.observation),
            "director": asdict(snap) if snap else None,
            "actions": actions or [],
            "nodes": report.nodes,
            "hp_boxes": report.hp_boxes,
            "raw_path": str(raw_path),
            "draw_path": str(draw_path),
        }
        (SAVE_DRAW_DIR / "latest_meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2),
            encoding="utf8",
        )
        trace_path = SAVE_DRAW_DIR / "trace.jsonl"
        with trace_path.open("a", encoding="utf8") as f:
            f.write(json.dumps(meta, ensure_ascii=False) + "\n")

        self._prune()
        return {"raw": str(raw_path), "draw": str(draw_path)}

    def _prune(self) -> None:
        for folder, suffix, limit in (
            (SAVE_DRAW_DIR, "_raw.png", self.max_frames),
            (SAVE_DRAW_DIR, "_draw.png", self.max_frames),
            (VISION_DIR, ".png", 200),
        ):
            files = sorted(folder.glob(f"*{suffix}"), key=lambda p: p.stat().st_mtime)
            for old in files[:-limit]:
                try:
                    old.unlink()
                except OSError:
                    pass


class MaaStrongholdRecognizer:
    """Thread-safe MaaFramework recognizer for live windows and offline images."""

    def __init__(self, cfg: BridgeConfig):
        self._lock = threading.Lock()
        self._active_cfg = cfg
        self._active_method = cfg.screencap_method
        self._last_report: RecognitionReport | None = None
        self._hwnd: int | None = None
        self._win_ctrl: Win32Controller | None = None
        self._win_method: str = ""

        DEBUG_ROOT.mkdir(parents=True, exist_ok=True)
        Toolkit.init_option(str(DEBUG_ROOT))
        Tasker.set_save_draw(bool(cfg.save_draw))

        res_dir = ensure_maa_resources(ROOT_DIR, cfg.screenbot_templates_dir, cfg.regions, bundle_dir=BUNDLE_DIR)
        self._resource = Resource()
        self._resource.post_bundle(res_dir).wait()
        self._action = _InspectFrameAction(self)
        self._resource.register_custom_action("InspectFrameAction", self._action)

    def sync_config(self, cfg: BridgeConfig) -> None:
        with self._lock:
            self._active_cfg = cfg
            Tasker.set_save_draw(bool(cfg.save_draw))
            if not FROZEN:
                res_dir = ensure_maa_resources(ROOT_DIR, cfg.screenbot_templates_dir, cfg.regions, bundle_dir=BUNDLE_DIR)
                self._resource.post_bundle(res_dir).wait()

    @staticmethod
    def find_window_hwnd(title: str) -> int | None:
        if not title:
            return None
        for w in Toolkit.find_desktop_windows():
            if title in (w.window_name or ""):
                return int(w.hwnd)
        return None

    def _ensure_win_controller(self, hwnd: int, method_name: str) -> Win32Controller:
        if (
            self._win_ctrl is not None
            and self._hwnd == hwnd
            and self._win_method == method_name
            and self._win_ctrl.connected
        ):
            return self._win_ctrl
        sc_enum = _SCREENCAP_MAP.get(method_name, MaaWin32ScreencapMethodEnum.FramePool)
        ctrl = Win32Controller(
            hwnd,
            screencap_method=sc_enum,
            mouse_method=MaaWin32InputMethodEnum.Seize,
            keyboard_method=MaaWin32InputMethodEnum.Seize,
        )
        ctrl.post_connection().wait()
        self._win_ctrl = ctrl
        self._hwnd = hwnd
        self._win_method = method_name
        return ctrl

    def _run_with_controller(self, ctrl) -> RecognitionReport | None:
        Tasker.set_save_draw(bool(self._active_cfg.save_draw))
        tasker = Tasker()
        tasker.bind(self._resource, ctrl)
        if not tasker.inited:
            return None
        self._last_report = None
        ctrl.post_screencap().wait()
        tasker.post_task("InspectFrame").wait()
        return self._last_report

    def analyze_window(self, cfg: BridgeConfig) -> RecognitionReport | None:
        with self._lock:
            self._active_cfg = cfg
            hwnd = self.find_window_hwnd(cfg.window_title)
            if not hwnd:
                return None
            self._active_method = cfg.screencap_method
            ctrl = self._ensure_win_controller(hwnd, cfg.screencap_method)
            return self._run_with_controller(ctrl)

    def analyze_image(
        self, img: np.ndarray, cfg: BridgeConfig, method_label: str = "ImageFile"
    ) -> RecognitionReport | None:
        with self._lock:
            self._active_cfg = cfg
            self._active_method = method_label
            ctrl = _MemoryController(img)
            ctrl.post_connection().wait()
            return self._run_with_controller(ctrl)
