"""Lightweight window capture & RapidOCR adapter modeled on screenbot_v2."""

import ctypes
from ctypes import wintypes
from pathlib import Path
import re
import time

import cv2
import mss
import numpy as np
import pygetwindow as gw

from .config import BridgeConfig, FACTIONS
from .state_machine import Observation

_ocr_engine = None
_tpl_cache: dict[str, np.ndarray] = {}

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


def _get_ocr():
    global _ocr_engine
    if _ocr_engine is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr_engine = RapidOCR()
    return _ocr_engine


def parse_roman(text: str) -> int | None:
    t = "".join(_ROMAN_UNI.get(ch, ch) for ch in text.strip())
    t = t.upper().replace(" ", "").replace("LEVEL", "").replace("LV", "")
    for ch in "L|1!ı]":
        t = t.replace(ch, "I")
    if not t or any(ch not in "IV" for ch in t):
        return None
    return _ROMAN_VAL.get(t)


def _crop(img: np.ndarray, region: list[int], scale: tuple[float, float]) -> np.ndarray | None:
    sx, sy = scale
    h, w = img.shape[:2]
    rl, rt = int(region[0] * sx), int(region[1] * sy)
    rw, rh = int(region[2] * sx), int(region[3] * sy)
    x0, y0 = max(0, rl), max(0, rt)
    x1, y1 = min(w, rl + rw), min(h, rt + rh)
    if x1 <= x0 or y1 <= y0:
        return None
    return img[y0:y1, x0:x1]


def _ocr_region(
    img: np.ndarray,
    region: list[int],
    scale: tuple[float, float],
    invert: bool = False,
    zoom: int = 2,
    pad: int = 12,
) -> list[tuple[str, float, float]]:
    crop = _crop(img, region, scale)
    if crop is None:
        return []
    work = crop
    if invert:
        g = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        _, bw = cv2.threshold(g, 120, 255, cv2.THRESH_BINARY_INV)
        work = cv2.cvtColor(bw, cv2.COLOR_GRAY2BGR)
    big = cv2.resize(work, None, fx=zoom, fy=zoom, interpolation=cv2.INTER_CUBIC)
    if pad:
        big = cv2.copyMakeBorder(big, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
    try:
        res, _ = _get_ocr()(big)
    except Exception:
        return []
    out = []
    sx, sy = scale
    ox, oy = region[0] * sx, region[1] * sy
    for box, text, _conf in (res or []):
        xs = [p[0] - pad for p in box]
        ys = [p[1] - pad for p in box]
        cx = ox + (sum(xs) / len(xs)) / zoom
        cy = oy + (sum(ys) / len(ys)) / zoom
        out.append((text.strip(), cx, cy))
    return out


class WindowCapturer:
    """Captures the game client area via Win32 PrintWindow with mss fallback."""

    PW_CLIENTONLY = 0x00000001
    PW_RENDERFULLCONTENT = 0x00000002

    def __init__(self):
        self._user32 = ctypes.windll.user32
        self._gdi32 = ctypes.windll.gdi32

    def find_window(self, title: str):
        if not title:
            return None
        for w in gw.getWindowsWithTitle(title):
            if w.width > 1 and w.height > 1:
                return getattr(w, "_hWnd", None)
        return None

    def client_rect_screen(self, hwnd: int) -> tuple[int, int, int, int]:
        pt = wintypes.POINT(0, 0)
        self._user32.ClientToScreen(hwnd, ctypes.byref(pt))
        rc = wintypes.RECT()
        self._user32.GetClientRect(hwnd, ctypes.byref(rc))
        return pt.x, pt.y, rc.right - rc.left, rc.bottom - rc.top

    def _print_window(self, hwnd: int) -> np.ndarray | None:
        _ox, _oy, w, h = self.client_rect_screen(hwnd)
        if w <= 1 or h <= 1:
            return None

        class _BIH(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long),
                ("biHeight", ctypes.c_long), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        hdc_win = self._user32.GetDC(hwnd)
        hdc_mem = self._gdi32.CreateCompatibleDC(hdc_win)
        hbmp = self._gdi32.CreateCompatibleBitmap(hdc_win, w, h)
        old = self._gdi32.SelectObject(hdc_mem, hbmp)
        try:
            ok = self._user32.PrintWindow(
                hwnd, hdc_mem, self.PW_CLIENTONLY | self.PW_RENDERFULLCONTENT
            )
            if not ok:
                return None
            bih = _BIH()
            bih.biSize = ctypes.sizeof(_BIH)
            bih.biWidth = w
            bih.biHeight = -h
            bih.biPlanes = 1
            bih.biBitCount = 32
            bih.biCompression = 0
            buf = np.empty((h, w, 4), dtype=np.uint8)
            rows = self._gdi32.GetDIBits(
                hdc_mem, hbmp, 0, h, buf.ctypes.data, ctypes.byref(bih), 0
            )
            if rows != h:
                return None
            img = buf[:, :, :3].copy()
            if img.mean() < 2.0:
                return None
            return img
        finally:
            self._gdi32.SelectObject(hdc_mem, old)
            self._gdi32.DeleteObject(hbmp)
            self._gdi32.DeleteDC(hdc_mem)
            self._user32.ReleaseDC(hwnd, hdc_win)

    def grab(self, title: str, background_mode: bool = True) -> tuple[np.ndarray | None, tuple[int, int, int, int] | None]:
        hwnd = self.find_window(title)
        if not hwnd:
            return None, None
        rect = self.client_rect_screen(hwnd)
        img = self._print_window(hwnd) if background_mode else None
        if img is None:
            ox, oy, w, h = rect
            if w <= 1 or h <= 1:
                return None, rect
            with mss.mss() as sct:
                raw = np.array(sct.grab({"left": ox, "top": oy, "width": w, "height": h}))
            img = raw[:, :, :3]
        return img, rect


class StrongholdOCR:
    """Extracts Stronghold Protocol round, phase, shop level, factions, and enemies."""

    LEVEL_BOX = (-28, -86, 56, 42)

    @staticmethod
    def _load_lv_template(templates_dir: str, lv: int) -> np.ndarray | None:
        key = f"{templates_dir}|{lv}"
        if key in _tpl_cache:
            return _tpl_cache[key]
        p = Path(templates_dir) / f"lv_{lv}.png"
        if not p.is_file():
            return None
        img = cv2.imread(str(p), cv2.IMREAD_COLOR)
        if img is not None:
            _tpl_cache[key] = img
        return img

    def _read_round(self, img: np.ndarray, reg: list[int], scale: tuple[float, float]) -> int | None:
        for inv in (False, True):
            for txt, _cx, _cy in _ocr_region(img, reg, scale, invert=inv, zoom=3, pad=16):
                m = re.search(r"(?:回合\s*)?(\d{1,2})", txt)
                if m:
                    val = int(m.group(1))
                    if 1 <= val <= 15:
                        return val
        return None

    def _read_shop_level(
        self, img: np.ndarray, reg: list[int], scale: tuple[float, float], templates_dir: str
    ) -> int | None:
        rows = _ocr_region(img, reg, scale, invert=False, zoom=2, pad=12)
        ux = uy = None
        for txt, cx, cy in rows:
            if "满级" in txt or "MAX" in txt.upper():
                return 6
            if "升级" in txt:
                ux, uy = cx, cy
        if ux is None or uy is None:
            return None

        sx, sy = scale
        ref_ux, ref_uy = ux / sx, uy / sy
        dx, dy, bw, bh = self.LEVEL_BOX
        box = [int(ref_ux + dx), int(ref_uy + dy), bw, bh]

        # Template match lv_1..lv_5 if available
        search = [box[0] - 40, box[1] - 30, box[2] + 80, box[3] + 60]
        area = _crop(img, search, scale)
        if area is not None and templates_dir:
            scores = []
            for lv in range(1, 6):
                tpl = self._load_lv_template(templates_dir, lv)
                if tpl is None:
                    continue
                if abs(sx - 1.0) > 1e-2 or abs(sy - 1.0) > 1e-2:
                    tpl = cv2.resize(
                        tpl,
                        (max(1, int(round(tpl.shape[1] * sx))), max(1, int(round(tpl.shape[0] * sy)))),
                        interpolation=cv2.INTER_AREA,
                    )
                if tpl.shape[0] > area.shape[0] or tpl.shape[1] > area.shape[1]:
                    continue
                s = float(cv2.matchTemplate(area, tpl, cv2.TM_CCOEFF_NORMED).max())
                if s >= 0.8:
                    scores.append((s, tpl.shape[1], lv))
            if scores:
                best = max(x[0] for x in scores)
                near = [x for x in scores if x[0] >= best - 0.08]
                return max(near, key=lambda x: x[1])[2]

        for inv in (False, True):
            for txt, _cx, _cy in _ocr_region(img, box, scale, invert=inv, zoom=4, pad=32):
                if "0" in txt:
                    continue
                v = parse_roman(txt)
                if v:
                    return v
        return None

    def _read_factions(self, img: np.ndarray, reg: list[int], scale: tuple[float, float]) -> dict[str, int]:
        rows = _ocr_region(img, reg, scale, invert=False, zoom=2, pad=16)
        sx, sy = scale
        found: dict[str, int] = {}
        for txt, cx, cy in rows:
            matched_faction = None
            for f in FACTIONS:
                if any(alias in txt for alias in _FACTION_ALIASES[f]):
                    matched_faction = f
                    break
            if not matched_faction:
                continue
            m = re.search(r"(\d+)(?:\s*/\s*\d+)?", txt)
            if m:
                found[matched_faction] = int(m.group(1))
                continue
            best_num = None
            best_dist = 1e9
            for nt, nx, ny in rows:
                if abs(ny - cy) > 28 * sy or not (-40 * sx <= nx - cx <= 140 * sx):
                    continue
                nm = re.search(r"^(\d+)(?:\s*/\s*\d+)?$", nt)
                if nm:
                    d = abs(nx - cx) + abs(ny - cy) * 2
                    if d < best_dist:
                        best_dist = d
                        best_num = int(nm.group(1))
            if best_num is not None:
                found[matched_faction] = best_num
        return found

    def _read_enemies(self, img: np.ndarray, cfg: BridgeConfig, scale: tuple[float, float]) -> int | None:
        mode = cfg.enemy_mode
        if mode == "red_hp_bars":
            roi = _crop(img, cfg.regions["battlefield"], scale)
            if roi is None:
                return None
            hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
            m1 = cv2.inRange(hsv, (0, 130, 120), (10, 255, 255))
            m2 = cv2.inRange(hsv, (170, 130, 120), (180, 255, 255))
            mask = cv2.bitwise_or(m1, m2)
            mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 2)))
            n, _lab, stats, _cents = cv2.connectedComponentsWithStats(mask)
            sx, sy = scale
            count = 0
            for i in range(1, n):
                w = stats[i, cv2.CC_STAT_WIDTH]
                h = stats[i, cv2.CC_STAT_HEIGHT]
                if 12 * sx <= w <= 80 * sx and 2 * sy <= h <= 12 * sy and w / max(1, h) >= 2.0:
                    count += 1
            return count

        reg = cfg.regions["enemy_count"]
        for inv in (False, True):
            for txt, _cx, _cy in _ocr_region(img, reg, scale, invert=inv, zoom=2, pad=12):
                m_slash = re.search(r"(\d+)\s*/\s*(\d+)", txt)
                if m_slash:
                    a, b = int(m_slash.group(1)), int(m_slash.group(2))
                    return max(0, b - a) if mode == "ocr_remaining_slash" else a
                m_num = re.search(r"(\d+)", txt)
                if m_num:
                    return int(m_num.group(1))
        return None

    def extract_observation(
        self, img: np.ndarray, cfg: BridgeConfig, now: float | None = None
    ) -> Observation:
        ts = now if now is not None else time.monotonic()
        h, w = img.shape[:2]
        scale = (w / 1280.0, h / 720.0)

        round_num = self._read_round(img, cfg.regions["round"], scale)
        banner_rows = _ocr_region(img, cfg.regions["phase_banner"], scale, zoom=2, pad=12)
        ready_rows = _ocr_region(img, cfg.regions["ready_btn"], scale, zoom=2, pad=12)

        prep_hit = any(
            any(tok in txt for tok in ("休息", "准备", "休"))
            for txt, _x, _y in banner_rows
        ) or any(
            any(tok in txt for tok in ("准备", "就绪"))
            for txt, _x, _y in ready_rows
        )

        if prep_hit:
            phase = "prep"
            in_match = True
        elif round_num is not None:
            phase = "battle"
            in_match = True
        else:
            return Observation(timestamp=ts, in_match=False, source="ocr")

        shop_level = None
        factions = None
        enemy_count = None
        if phase == "prep":
            shop_level = self._read_shop_level(
                img, cfg.regions["upgrade_area"], scale, cfg.screenbot_templates_dir
            )
            factions = self._read_factions(img, cfg.regions["factions"], scale)
        else:
            enemy_count = self._read_enemies(img, cfg, scale)

        return Observation(
            timestamp=ts,
            in_match=in_match,
            phase=phase,
            round_num=round_num,
            shop_level=shop_level,
            factions=factions,
            enemy_count=enemy_count,
            source="ocr",
        )


def draw_debug_overlay(img: np.ndarray, cfg: BridgeConfig) -> np.ndarray:
    vis = img.copy()
    h, w = vis.shape[:2]
    sx, sy = w / 1280.0, h / 720.0
    palette = [
        (80, 220, 255), (120, 255, 140), (255, 190, 90),
        (240, 120, 255), (90, 160, 255), (100, 100, 255), (200, 200, 200),
    ]
    for idx, (name, reg) in enumerate(cfg.regions.items()):
        x0, y0 = int(reg[0] * sx), int(reg[1] * sy)
        x1, y1 = int((reg[0] + reg[2]) * sx), int((reg[1] + reg[3]) * sy)
        col = palette[idx % len(palette)]
        cv2.rectangle(vis, (x0, y0), (x1, y1), col, 2)
        cv2.putText(vis, name, (x0 + 4, max(16, y0 + 18)), cv2.FONT_HERSHEY_SIMPLEX, 0.55, col, 2)
    return vis
