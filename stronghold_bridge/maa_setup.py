"""Prepare MaaFramework resource bundle (OCR ONNX models, templates, pipeline)."""

import json
from pathlib import Path
import shutil

from .config import DEFAULT_REGIONS


def ensure_maa_resources(
    root_dir: Path,
    screenbot_templates_dir: str = "",
    regions: dict[str, list[int]] | None = None,
    bundle_dir: Path | None = None,
) -> Path:
    b_res = (Path(bundle_dir) / "maa_resource") if bundle_dir else (Path(root_dir) / "maa_resource")
    if (b_res / "model" / "ocr" / "det.onnx").is_file() and bundle_dir is not None and Path(bundle_dir) != Path(root_dir):
        return b_res

    res_dir = Path(root_dir) / "maa_resource"
    ocr_dir = res_dir / "model" / "ocr"
    img_dir = res_dir / "image"
    pipe_dir = res_dir / "pipeline"
    ocr_dir.mkdir(parents=True, exist_ok=True)
    img_dir.mkdir(parents=True, exist_ok=True)
    pipe_dir.mkdir(parents=True, exist_ok=True)

    det_dst = ocr_dir / "det.onnx"
    rec_dst = ocr_dir / "rec.onnx"
    keys_dst = ocr_dir / "keys.txt"

    if not det_dst.is_file() or not rec_dst.is_file():
        import rapidocr_onnxruntime
        src_models = Path(rapidocr_onnxruntime.__file__).parent / "models"
        if not det_dst.is_file():
            shutil.copy2(src_models / "ch_PP-OCRv4_det_infer.onnx", det_dst)
        if not rec_dst.is_file():
            shutil.copy2(src_models / "ch_PP-OCRv4_rec_infer.onnx", rec_dst)
    if not keys_dst.is_file():
        import onnxruntime as ort
        sess = ort.InferenceSession(str(rec_dst), providers=["CPUExecutionProvider"])
        chars = sess.get_modelmeta().custom_metadata_map.get("character", "")
        if not chars:
            raise RuntimeError("Missing 'character' metadata in rec.onnx")
        keys_dst.write_text(chars.replace("\r\n", "\n"), encoding="utf8", newline="\n")

    if screenbot_templates_dir:
        tdir = Path(screenbot_templates_dir)
        for lv in range(1, 6):
            src = tdir / f"lv_{lv}.png"
            dst = img_dir / f"lv_{lv}.png"
            if src.is_file() and not dst.is_file():
                shutil.copy2(src, dst)

    reg = regions or DEFAULT_REGIONS
    pipeline = {
        "InspectFrame": {
            "recognition": "DirectHit",
            "action": "Custom",
            "custom_action": "InspectFrameAction",
        },
        "RecRound": {
            "recognition": "OCR",
            "roi": list(reg.get("round", DEFAULT_REGIONS["round"])),
        },
        "RecPrepBanner": {
            "recognition": "OCR",
            "roi": list(reg.get("phase_banner", DEFAULT_REGIONS["phase_banner"])),
        },
        "RecPrepReady": {
            "recognition": "OCR",
            "roi": list(reg.get("ready_btn", DEFAULT_REGIONS["ready_btn"])),
        },
        "RecUpgradeText": {
            "recognition": "OCR",
            "roi": list(reg.get("upgrade_area", DEFAULT_REGIONS["upgrade_area"])),
        },
        "RecFactions": {
            "recognition": "OCR",
            "roi": list(reg.get("factions", DEFAULT_REGIONS["factions"])),
        },
        "RecEnemyCount": {
            "recognition": "OCR",
            "roi": list(reg.get("enemy_count", DEFAULT_REGIONS["enemy_count"])),
        },
        "RecShopRoman": {
            "recognition": "OCR",
            "roi": [0, 500, 500, 200],
        },
        "RecOverlayTitle": {
            "recognition": "OCR",
            "roi": list(reg.get("overlay_title", DEFAULT_REGIONS["overlay_title"])),
        },
    }
    for lv in range(1, 6):
        if (img_dir / f"lv_{lv}.png").is_file():
            pipeline[f"RecShopLv{lv}"] = {
                "recognition": "TemplateMatch",
                "template": f"lv_{lv}.png",
                "threshold": 0.72,
                "roi": [0, 500, 500, 200],
            }

    (pipe_dir / "stronghold.json").write_text(
        json.dumps(pipeline, ensure_ascii=False, indent=2),
        encoding="utf8",
    )
    return res_dir
