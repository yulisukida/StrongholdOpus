"""Multi-user isolated AoE4 cloud streaming gateway (max 4 concurrent sessions)."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

from telemetry_store import TelemetryStore

BASE_DIR = Path("/srv/minecraft-data/aoe4_music")
WORKER_SCRIPT = Path(__file__).resolve().parent / "slot_worker.py"
SESSION_LOG_PATH = BASE_DIR / "sessions.jsonl"
BJT = timezone(timedelta(hours=8))
MAX_SESSIONS = 4
IDLE_NO_STREAM_SEC = 90.0
IDLE_NO_CMD_SEC = 1200.0
LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 8780
_LOG_LOCK = threading.Lock()


def _fmt_bjt(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=BJT).strftime("%Y-%m-%d %H:%M:%S")


def _write_session_log(entry: dict, summary: str) -> None:
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with _LOG_LOCK:
        try:
            with SESSION_LOG_PATH.open("a", encoding="utf8") as f:
                f.write(line)
        except OSError:
            pass
    print(summary, flush=True)


@dataclass
class SessionSlot:
    slot_id: int
    session_id: str | None = None
    proc: subprocess.Popen | None = None
    sock_path: Path | None = None
    created_at: float = 0.0
    last_cmd_at: float = 0.0
    last_stream_at: float = 0.0
    active_streams: int = 0
    client_ip: str = ""
    started_wall: float = 0.0
    stream_bytes: int = 0


class GatewayManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.slots = [SessionSlot(i) for i in range(MAX_SESSIONS)]

    def active_count(self) -> int:
        with self.lock:
            return sum(1 for s in self.slots if s.session_id is not None)

    def create_session(self, client_ip: str = "") -> tuple[bool, dict]:
        with self.lock:
            free = next((s for s in self.slots if s.session_id is None), None)
            if free is None:
                return False, {"ok": False, "error": f"服务器已满（当前 {MAX_SESSIONS}/{MAX_SESSIONS} 路在线），请稍后再试或使用本地 assets"}
            sid = secrets.token_hex(8)
            sock_path = BASE_DIR / "run" / f"slot_{free.slot_id}.sock"
            if sock_path.exists():
                sock_path.unlink()
            proc = subprocess.Popen(
                [
                    "ip",
                    "netns",
                    "exec",
                    f"aoe4_s{free.slot_id}",
                    sys.executable,
                    str(WORKER_SCRIPT),
                    str(free.slot_id),
                    str(BASE_DIR),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            now = time.monotonic()
            wall_now = time.time()
            free.session_id = sid
            free.proc = proc
            free.sock_path = sock_path
            free.created_at = now
            free.last_cmd_at = now
            free.last_stream_at = now
            free.active_streams = 0
            free.client_ip = client_ip
            free.started_wall = wall_now
            free.stream_bytes = 0

        # Wait outside lock for Unix socket readiness
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                self.close_session(sid, reason="startup_failed")
                return False, {"ok": False, "error": "云端引擎实例启动失败"}
            if sock_path.exists():
                try:
                    st, _ = self._unix_request(sock_path, "GET", "/cmd/devices", None)
                    if st == 200:
                        start_str = _fmt_bjt(wall_now)
                        _write_session_log(
                            {
                                "event": "open",
                                "ip": client_ip,
                                "session_id": sid,
                                "slot": free.slot_id,
                                "start_time": start_str,
                            },
                            f"[SESSION OPEN] ip={client_ip} sid={sid} slot={free.slot_id} start={start_str}",
                        )
                        return True, {
                            "ok": True,
                            "session_id": sid,
                            "slot": free.slot_id,
                            "stream_url": f"/api/s/{sid}/stream.mp3",
                            "codec": "mp3_192k",
                        }
                except Exception:
                    pass
            time.sleep(0.25)

        self.close_session(sid, reason="startup_timeout")
        return False, {"ok": False, "error": "云端引擎实例启动超时"}

    def get_slot(self, sid: str) -> SessionSlot | None:
        with self.lock:
            return next((s for s in self.slots if s.session_id == sid), None)

    def close_session(self, sid: str, reason: str = "client_close") -> bool:
        with self.lock:
            slot = next((s for s in self.slots if s.session_id == sid), None)
            if slot is None:
                return False
            proc = slot.proc
            sock_path = slot.sock_path
            client_ip = slot.client_ip
            slot_id = slot.slot_id
            started_wall = slot.started_wall
            stream_bytes = slot.stream_bytes
            slot.session_id = None
            slot.proc = None
            slot.sock_path = None
            slot.active_streams = 0
            slot.client_ip = ""
            slot.started_wall = 0.0
            slot.stream_bytes = 0
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(4)
            except Exception:
                proc.kill()
        if sock_path and sock_path.exists():
            try:
                sock_path.unlink()
            except OSError:
                pass
        end_wall = time.time()
        dur_sec = round(max(0.0, end_wall - started_wall), 1) if started_wall else 0.0
        stream_mb = round(stream_bytes / (1024 * 1024), 2)
        start_str = _fmt_bjt(started_wall) if started_wall else ""
        end_str = _fmt_bjt(end_wall)
        _write_session_log(
            {
                "event": "close",
                "ip": client_ip,
                "session_id": sid,
                "slot": slot_id,
                "start_time": start_str,
                "end_time": end_str,
                "duration_sec": dur_sec,
                "stream_mb": stream_mb,
                "reason": reason,
            },
            f"[SESSION CLOSE] ip={client_ip} sid={sid} slot={slot_id} start={start_str} end={end_str} dur={dur_sec}s mb={stream_mb} reason={reason}",
        )
        return True

    def reap_idle(self) -> None:
        now = time.monotonic()
        to_close: list[tuple[str, str]] = []
        with self.lock:
            for s in self.slots:
                if s.session_id is None:
                    continue
                if s.proc is not None and s.proc.poll() is not None:
                    to_close.append((s.session_id, "reap_proc_exit"))
                elif s.active_streams == 0 and (now - max(s.created_at, s.last_stream_at)) > IDLE_NO_STREAM_SEC:
                    to_close.append((s.session_id, "reap_no_stream"))
                elif (now - s.last_cmd_at) > IDLE_NO_CMD_SEC:
                    to_close.append((s.session_id, "reap_idle_cmd"))
        for sid, reason in to_close:
            self.close_session(sid, reason=reason)

    @staticmethod
    def _unix_request(sock_path: Path, method: str, path: str, body: bytes | None) -> tuple[int, bytes]:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(4.0)
        try:
            s.connect(str(sock_path))
            req = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
            if body is not None:
                req += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
                s.sendall(req.encode() + body)
            else:
                req += "\r\n"
                s.sendall(req.encode())
            buf = bytearray()
            while True:
                chunk = s.recv(8192)
                if not chunk:
                    break
                buf.extend(chunk)
            raw = bytes(buf)
            hdr_end = raw.find(b"\r\n\r\n")
            if hdr_end < 0:
                return 502, b'{"ok":false,"error":"bad upstream response"}'
            status_line = raw[:hdr_end].split(b"\r\n", 1)[0]
            code = int(status_line.split()[1])
            return code, raw[hdr_end + 4:]
        finally:
            s.close()


MANAGER = GatewayManager()
TELEMETRY = TelemetryStore(BASE_DIR / "telemetry.db")
_VER_CACHE: dict = {"ts": 0.0, "data": None}
_VER_LOCK = threading.Lock()
GITHUB_LATEST_API = "https://api.github.com/repos/yulisukida/StrongholdOpus/releases/latest"
FALLBACK_VERSION = "1.2.0"
FALLBACK_RELEASE_URL = "https://github.com/yulisukida/StrongholdOpus/releases/latest"


def _get_latest_version_info() -> dict:
    now = time.monotonic()
    with _VER_LOCK:
        if _VER_CACHE["data"] is not None and (now - _VER_CACHE["ts"]) < 600.0:
            return _VER_CACHE["data"]
    info = {
        "ok": True,
        "latest_version": FALLBACK_VERSION,
        "release_url": FALLBACK_RELEASE_URL,
        "notes": "",
    }
    try:
        req = urllib.request.Request(
            GITHUB_LATEST_API,
            headers={"User-Agent": "StrongholdOpus-Gateway", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            gh = json.loads(resp.read().decode("utf-8", "ignore"))
        tag = str(gh.get("tag_name") or "").lstrip("vV").strip()
        if tag:
            info["latest_version"] = tag
        if gh.get("html_url"):
            info["release_url"] = str(gh["html_url"])
        if gh.get("name"):
            info["notes"] = str(gh["name"])
    except Exception:
        pass
    with _VER_LOCK:
        _VER_CACHE["ts"] = now
        _VER_CACHE["data"] = info
    return info


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _send_json(self, code: int, obj: dict | bytes):
        data = obj if isinstance(obj, (bytes, bytearray)) else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(data)

    def _client_ip(self) -> str:
        xff = self.headers.get("X-Forwarded-For", "").strip()
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0]

    def _send_bytes(self, code: int, content_type: str, data: bytes, extra_headers: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        date_arg = (qs.get("date") or [None])[0]

        if path == "/api/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "mode": "cloud_gateway",
                    "active_sessions": MANAGER.active_count(),
                    "max_sessions": MAX_SESSIONS,
                    "codec": "mp3_192k",
                },
            )
            return

        if path == "/api/version":
            self._send_json(200, _get_latest_version_info())
            return

        if path == "/stats":
            self._send_bytes(200, "text/html; charset=utf-8", TELEMETRY.render_daily_html(date_arg))
            return

        if path == "/api/stats/daily.json":
            self._send_json(200, TELEMETRY.daily_summary(date_arg))
            return

        if path == "/api/stats/daily.csv":
            csv_bytes = TELEMETRY.render_daily_csv(date_arg)
            fname = f"stronghold_stats_{date_arg or 'today'}.csv"
            self._send_bytes(
                200,
                "text/csv; charset=utf-8",
                csv_bytes,
                {"Content-Disposition": f'attachment; filename="{fname}"'},
            )
            return

        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "s":
            sid, action = parts[2], parts[3]
            slot = MANAGER.get_slot(sid)
            if slot is None or slot.sock_path is None:
                self._send_json(404, {"ok": False, "error": "session not found"})
                return
            if action == "devices":
                slot.last_cmd_at = time.monotonic()
                st, data = MANAGER._unix_request(slot.sock_path, "GET", "/cmd/devices", None)
                self._send_json(st, data)
                return
            if action == "stream.mp3":
                self._proxy_mp3(slot)
                return

        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        if self.path in ("/api/telemetry/heartbeat", "/api/telemetry/end"):
            n = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(n) if n > 0 else b"{}"
            try:
                j = json.loads(raw.decode("utf-8", "ignore"))
                TELEMETRY.record_heartbeat(
                    ip=self._client_ip(),
                    client_id=str(j.get("client_id") or "anon"),
                    mode=str(j.get("mode") or "local"),
                    version=str(j.get("version") or "unknown"),
                    playing=bool(j.get("playing", False)),
                    delta_sec=int(j.get("delta_sec", 0) or 0),
                )
                self._send_json(200, {"ok": True})
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if self.path == "/api/session/create":
            ok, res = MANAGER.create_session(client_ip=self.client_address[0])
            self._send_json(200 if ok else 503, res)
            return

        parts = self.path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "s":
            sid, action = parts[2], parts[3]
            if action == "close":
                closed = MANAGER.close_session(sid)
                self._send_json(200 if closed else 404, {"ok": closed})
                return
            if action in ("event", "state", "switch", "rtpc", "stop", "gain"):
                slot = MANAGER.get_slot(sid)
                if slot is None or slot.sock_path is None:
                    self._send_json(404, {"ok": False, "error": "session not found"})
                    return
                n = int(self.headers.get("Content-Length", "0") or "0")
                body = self.rfile.read(n) if n > 0 else b"{}"
                slot.last_cmd_at = time.monotonic()
                st, data = MANAGER._unix_request(slot.sock_path, "POST", f"/cmd/{action}", body)
                self._send_json(st, data)
                return

        self._send_json(404, {"ok": False, "error": "not found"})

    def _proxy_mp3(self, slot: SessionSlot):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(20.0)
        with MANAGER.lock:
            slot.active_streams += 1
        try:
            sock.connect(str(slot.sock_path))
            sock.sendall(b"GET /stream.mp3 HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise RuntimeError("upstream closed before headers")
                buf.extend(chunk)
            hdr_end = buf.find(b"\r\n\r\n")
            initial = bytes(buf[hdr_end + 4:])

            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            if initial:
                slot.stream_bytes += len(initial)
                self.wfile.write(initial)
                self.wfile.flush()
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                slot.last_stream_at = time.monotonic()
                slot.stream_bytes += len(chunk)
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError, RuntimeError):
            pass
        finally:
            sock.close()
            with MANAGER.lock:
                slot.active_streams = max(0, slot.active_streams - 1)
                slot.last_stream_at = time.monotonic()


def main():
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    (BASE_DIR / "run").mkdir(parents=True, exist_ok=True)

    def _reaper():
        while True:
            time.sleep(10.0)
            MANAGER.reap_idle()

    threading.Thread(target=_reaper, daemon=True).start()
    srv = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), GatewayHandler)
    print(f"AoE4 Cloud Gateway listening on {LISTEN_HOST}:{LISTEN_PORT} (max={MAX_SESSIONS})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
