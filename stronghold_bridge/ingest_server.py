"""Optional local HTTP ingest server so external OCR scripts can push observations."""

from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import queue
import threading
import time
from typing import Callable

from .state_machine import DirectorSnapshot, Observation


class IngestServer:
    """Listens on 127.0.0.1:<port> for POST /observation and GET /status."""

    def __init__(
        self,
        port: int,
        obs_queue: queue.Queue,
        status_fn: Callable[[], DirectorSnapshot],
    ):
        self.port = int(port)
        self.obs_queue = obs_queue
        self.status_fn = status_fn
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        if self._server is not None:
            return True
        obs_q = self.obs_queue
        status_fn = self.status_fn

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send(self, code: int, data: dict):
                body = json.dumps(data, ensure_ascii=False).encode("utf8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/status":
                    self._send(200, {"ok": True, "state": asdict(status_fn())})
                else:
                    self._send(404, {"ok": False, "error": "not found"})

            def do_POST(self):
                if self.path != "/observation":
                    self._send(404, {"ok": False, "error": "not found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(min(length, 65536))
                    data = json.loads(raw.decode("utf8"))
                    obs = Observation(
                        timestamp=time.monotonic(),
                        in_match=bool(data.get("in_match", True)),
                        phase=data.get("phase"),
                        round_num=data.get("round"),
                        shop_level=data.get("shop_level"),
                        factions=data.get("factions"),
                        enemy_count=data.get("enemy_count"),
                        source="http",
                    )
                    obs_q.put(obs)
                    self._send(200, {"ok": True, "state": asdict(status_fn())})
                except Exception as exc:
                    self._send(400, {"ok": False, "error": str(exc)})

        try:
            self._server = ThreadingHTTPServer(("127.0.0.1", self.port), _Handler)
        except OSError:
            self._server = None
            return False
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
