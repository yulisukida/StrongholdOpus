"""Non-blocking update checker and daily listening telemetry reporter."""

import json
import re
import threading
import time
import urllib.request

from .config import APP_VERSION

GITHUB_LATEST_API = "https://api.github.com/repos/yulisukida/StrongholdOpus/releases/latest"


def parse_version(ver: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(ver or ""))
    return tuple(int(x) for x in nums) if nums else (0,)


def is_newer_version(latest: str, current: str) -> bool:
    a = parse_version(latest)
    b = parse_version(current)
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return a > b


def check_for_update(server_url: str, current_version: str = APP_VERSION) -> dict | None:
    """Return update info dict if a newer version exists, else None. Never raises."""
    base = (server_url or "").strip().rstrip("/")
    if base:
        try:
            req = urllib.request.Request(f"{base}/api/version", headers={"User-Agent": f"StrongholdOpus/{current_version}"})
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
            latest = str(data.get("latest_version") or "").strip()
            if latest and is_newer_version(latest, current_version):
                return {
                    "latest_version": latest,
                    "release_url": str(data.get("release_url") or "https://github.com/yulisukida/StrongholdOpus/releases/latest"),
                    "notes": str(data.get("notes") or ""),
                }
            if latest:
                return None
        except Exception:
            pass

    try:
        req = urllib.request.Request(
            GITHUB_LATEST_API,
            headers={"User-Agent": f"StrongholdOpus/{current_version}", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            gh = json.loads(resp.read().decode("utf-8", "ignore"))
        latest = str(gh.get("tag_name") or "").lstrip("vV").strip()
        if latest and is_newer_version(latest, current_version):
            return {
                "latest_version": latest,
                "release_url": str(gh.get("html_url") or "https://github.com/yulisukida/StrongholdOpus/releases/latest"),
                "notes": str(gh.get("name") or ""),
            }
    except Exception:
        pass
    return None


class TelemetryReporter:
    """Periodically reports local/cloud listening duration to the server."""

    def __init__(self, server_url: str, client_id: str, version: str, get_state):
        self.server_url = (server_url or "").strip().rstrip("/")
        self.client_id = client_id
        self.version = version
        self.get_state = get_state
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_tick = time.monotonic()

    def start(self) -> None:
        if not self.server_url or self._thread is not None:
            return
        self._last_tick = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _post(self, path: str, payload: dict, timeout: float = 3.0) -> None:
        if not self.server_url:
            return
        try:
            req = urllib.request.Request(
                f"{self.server_url}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": f"StrongholdOpus/{self.version}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout):
                pass
        except Exception:
            pass

    def _send_tick(self, path: str = "/api/telemetry/heartbeat", timeout: float = 3.0) -> None:
        now = time.monotonic()
        elapsed = int(round(max(0.0, now - self._last_tick)))
        self._last_tick = now
        try:
            mode, playing, civ, age = self.get_state()
        except Exception:
            mode, playing, civ, age = "local", False, "", 1
        delta = elapsed if playing else 0
        self._post(
            path,
            {
                "client_id": self.client_id,
                "version": self.version,
                "mode": mode,
                "playing": bool(playing),
                "delta_sec": min(120, max(0, delta)),
                "civ": civ,
                "age": age,
            },
            timeout=timeout,
        )

    def _run(self) -> None:
        self._send_tick("/api/telemetry/heartbeat")
        while not self._stop.wait(30.0):
            self._send_tick("/api/telemetry/heartbeat")

    def stop_and_flush(self) -> None:
        self._stop.set()
        self._send_tick("/api/telemetry/end", timeout=1.5)
