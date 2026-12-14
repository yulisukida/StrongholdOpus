"""Built-in AoE4 Wwise engine manager (with external port 8765 fallback)."""

from pathlib import Path
import re
import subprocess
import time
try:
    import winreg
except ImportError:
    winreg = None

from .config import APP_DIR, BUNDLE_DIR, ROOT_DIR
from .player_client import AoE4PlayerClient


def normalize_audio_dir(path) -> Path | None:
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        return None
    for c in (p, p / "cardinal", p / "assets", p.parent, p.parent.parent):
        if (c / "audio" / "Media").is_dir() and (c / "audiohigh" / "Media").is_dir():
            return c.resolve()
    return None


def detect_audio_dir(saved_dir: str = "") -> Path | None:
    for candidate in (
        saved_dir,
        APP_DIR / "assets",
        APP_DIR,
        Path(r"C:\Users\win11\Desktop\AoE4Music\assets"),
    ):
        found = normalize_audio_dir(candidate)
        if found:
            return found

    steam_roots = []
    if winreg is not None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
                val, _ = winreg.QueryValueEx(k, "SteamPath")
                if val:
                    steam_roots.append(Path(val))
        except OSError:
            pass
    steam_roots.extend([Path(r"C:\Program Files (x86)\Steam"), Path(r"C:\Program Files\Steam")])
    lib_roots = list(steam_roots)
    for sr in steam_roots:
        vdf = sr / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            try:
                txt = vdf.read_text(encoding="utf8", errors="ignore")
                for m in re.finditer(r'"path"\s+"([^"]+)"', txt):
                    lib_roots.append(Path(m.group(1).replace("\\\\", "\\")))
            except OSError:
                pass
    for d in ("C", "D", "E", "F", "G", "H"):
        lib_roots.extend(
            [
                Path(rf"{d}:\SteamLibrary"),
                Path(rf"{d}:\Steam"),
                Path(rf"{d}:\XboxGames\Age of Empires IV\Content"),
            ]
        )
    for root in lib_roots:
        for sub in (root / "steamapps" / "common" / "Age of Empires IV" / "cardinal", root / "cardinal", root):
            found = normalize_audio_dir(sub)
            if found:
                return found
    return None


def find_wrapper_exe(saved_exe: str = "") -> Path | None:
    candidates = [
        saved_exe,
        BUNDLE_DIR / "wwise_wrapper.exe",
        APP_DIR / "wwise_wrapper.exe",
        APP_DIR / "build" / "Release" / "wwise_wrapper.exe",
        Path(r"C:\Users\win11\Desktop\AoE4Music\build\Release\wwise_wrapper.exe"),
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return Path(c).resolve()
    return None


class AoE4EngineManager:
    """Manages an internal wwise_wrapper.exe or attaches to an external player."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8765):
        self.host = host
        self.port = int(port)
        self.mode = "none"  # "none" | "external" | "managed"
        self.proc: subprocess.Popen | None = None
        self.audio_dir: Path | None = None
        self.wrapper_exe: Path | None = None
        self.log_path = ROOT_DIR / "debug" / "aoe4_engine.log"

    def ensure_started(self, audio_dir: str = "", wrapper_exe: str = "") -> tuple[bool, str]:
        client = AoE4PlayerClient(self.host, self.port, dry_run=False)
        if client.ping():
            if self.proc is not None and self.proc.poll() is None:
                self.mode = "managed"
                return True, f"内置 AoE4 引擎已就绪 (端口 {self.port})"
            self.mode = "external"
            return True, f"已连接外部播放器端口 {self.port}"

        resolved_wrapper = find_wrapper_exe(wrapper_exe)
        if not resolved_wrapper:
            self.mode = "none"
            return False, "未找到 wwise_wrapper.exe，也未检测到外部播放器"
        resolved_audio = detect_audio_dir(audio_dir)
        if not resolved_audio:
            self.mode = "none"
            return False, "未找到 AoE4 音频目录 (assets / cardinal)"

        self.wrapper_exe = resolved_wrapper
        self.audio_dir = resolved_audio
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("wb") as log:
            self.proc = subprocess.Popen(
                [str(resolved_wrapper), str(resolved_audio), "--desktop"],
                cwd=str(resolved_wrapper.parent),
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=log,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                self.proc = None
                self.mode = "none"
                return False, f"内置引擎启动退出，请检查 {self.log_path.name}"
            if client.ping():
                self.mode = "managed"
                return True, f"内置 AoE4 引擎已就绪 (端口 {self.port})"
            time.sleep(0.15)
        self.stop()
        return False, "内置 AoE4 引擎启动超时"

    def reload_audio_dir(self, new_dir: Path) -> tuple[bool, str]:
        if self.mode == "external":
            return False, "当前正在使用外部播放器，请在外部播放器中切换目录"
        self.stop()
        return self.ensure_started(str(new_dir), str(self.wrapper_exe or ""))

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
                self.proc.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.terminate()
                try:
                    self.proc.wait(2)
                except subprocess.TimeoutExpired:
                    pass
        self.proc = None
        if self.mode == "managed":
            self.mode = "none"
