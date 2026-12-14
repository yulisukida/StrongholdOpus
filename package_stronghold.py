"""Package standalone StrongholdOpus.exe with MaaFramework, OCR models, and AoE4 engine."""

from pathlib import Path
import subprocess
import sys

from stronghold_bridge.config import BridgeConfig, ROOT_DIR
from stronghold_bridge.engine_manager import find_wrapper_exe
from stronghold_bridge.maa_setup import ensure_maa_resources


def main():
    cfg = BridgeConfig.load()
    res_dir = ensure_maa_resources(ROOT_DIR, cfg.screenbot_templates_dir, cfg.regions)
    wrapper = find_wrapper_exe(cfg.wrapper_exe)
    if not wrapper or not wrapper.is_file():
        raise FileNotFoundError("Missing wwise_wrapper.exe. Build or supply C++ engine first.")

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        "StrongholdOpus",
        "--icon",
        str(ROOT_DIR / "companion.ico"),
        "--distpath",
        str(ROOT_DIR / "dist"),
        "--workpath",
        str(ROOT_DIR / "build" / "package_stronghold"),
        "--specpath",
        str(ROOT_DIR / "build"),
        "--collect-all",
        "maa",
        "--collect-all",
        "miniaudio",
        "--hidden-import",
        "_cffi_backend",
        "--add-data",
        f"{ROOT_DIR / 'audio_catalog.json'};.",
        "--add-data",
        f"{ROOT_DIR / 'availability.json'};.",
        "--add-data",
        f"{ROOT_DIR / 'companion.ico'};.",
        "--add-data",
        f"{res_dir};maa_resource",
        "--add-binary",
        f"{wrapper};.",
        "--exclude-module",
        "rapidocr_onnxruntime",
        "--exclude-module",
        "onnxruntime",
        "--exclude-module",
        "matplotlib",
        "--exclude-module",
        "scipy",
        "--exclude-module",
        "torch",
        str(ROOT_DIR / "stronghold_music.py"),
    ]
    msvcp = Path(r"C:\Windows\System32\msvcp140.dll")
    if msvcp.is_file():
        cmd.extend(["--add-binary", f"{msvcp};."])

    subprocess.run(cmd, cwd=ROOT_DIR, check=True)


if __name__ == "__main__":
    main()
