"""Per-session isolated worker running inside a Linux network namespace.

Starts one Wine wwise_wrapper.exe instance on 127.0.0.1:8765 / 8766 and
exposes a Unix domain socket for control forwarding and 192kbps MP3 streaming.
"""

from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import time


class UnixThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def _find_wine() -> str:
    return shutil.which("wine64") or shutil.which("wine") or "/usr/lib/wine/wine64"


class SlotWorker:
    def __init__(self, slot_id: int, base_dir: Path):
        self.slot_id = slot_id
        self.base_dir = base_dir
        self.sock_path = base_dir / "run" / f"slot_{slot_id}.sock"
        self.assets_dir = base_dir / "assets"
        self.bin_dir = base_dir / "bin"
        self.wine_prefix = base_dir / "wine_slots" / f"slot_{slot_id}"
        self.proc: subprocess.Popen | None = None

    def start_engine(self) -> None:
        self.wine_prefix.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["WINEDEBUG"] = "-all"
        env["WINEPREFIX"] = str(self.wine_prefix)
        wine_bin = _find_wine()
        self.proc = subprocess.Popen(
            [
                "nice",
                "-n",
                "10",
                wine_bin,
                str(self.bin_dir / "wwise_cloud_wrapper.exe"),
                str(self.assets_dir),
                "--desktop",
            ],
            cwd=str(self.bin_dir),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"wwise_wrapper exited early ({self.proc.returncode})")
            try:
                status, _ = self.forward_local("GET", "/devices", None)
                if status == 200:
                    break
            except Exception:
                time.sleep(0.2)
        else:
            raise RuntimeError("wwise_wrapper startup timeout")

        status, body = self.forward_local("POST", "/output", json.dumps({"mode": "lan", "device_id": 0}).encode())
        if status != 200:
            raise RuntimeError(f"Failed to enable LAN capture: {status} {body}")

    def forward_local(self, method: str, path: str, body: bytes | None) -> tuple[int, bytes]:
        conn = HTTPConnection("127.0.0.1", 8765, timeout=3.0)
        try:
            headers = {"Host": "127.0.0.1:8765"}
            if method == "POST":
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def stop_engine(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
                self.proc.wait(3)
            except Exception:
                self.proc.terminate()
                try:
                    self.proc.wait(2)
                except Exception:
                    self.proc.kill()


def make_handler(worker: SlotWorker):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def address_string(self):
            return f"slot_{worker.slot_id}"

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path == "/stream.mp3":
                self._stream_mp3()
                return
            if self.path == "/cmd/devices":
                try:
                    st, data = worker.forward_local("GET", "/devices", None)
                    self.send_response(st)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except Exception as exc:
                    err = json.dumps({"ok": False, "error": str(exc)}).encode()
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            if not self.path.startswith("/cmd/"):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            n = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(n) if n > 0 else b"{}"
            target = "/" + self.path[len("/cmd/"):]
            try:
                st, data = worker.forward_local("POST", target, body)
                self.send_response(st)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as exc:
                err = json.dumps({"ok": False, "error": str(exc)}).encode()
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)

        def _stream_mp3(self):
            import threading

            ff = subprocess.Popen(
                [
                    "nice",
                    "-n",
                    "10",
                    "ffmpeg",
                    "-loglevel",
                    "error",
                    "-fflags",
                    "+nobuffer",
                    "-flags",
                    "+low_delay",
                    "-f",
                    "s16le",
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    "-i",
                    "pipe:0",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "192k",
                    "-flush_packets",
                    "1",
                    "-f",
                    "mp3",
                    "-",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            stop_feed = threading.Event()

            def _feed():
                pcm_sock = None
                try:
                    pcm_sock = socket.create_connection(("127.0.0.1", 8766), timeout=5.0)
                    pcm_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    while not stop_feed.is_set():
                        chunk = pcm_sock.recv(8192)
                        if not chunk:
                            break
                        ff.stdin.write(chunk)
                        ff.stdin.flush()
                except Exception:
                    pass
                finally:
                    if pcm_sock is not None:
                        try:
                            pcm_sock.close()
                        except Exception:
                            pass
                    try:
                        ff.stdin.close()
                    except Exception:
                        pass

            feeder = threading.Thread(target=_feed, daemon=True)
            feeder.start()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                while True:
                    chunk = os.read(ff.stdout.fileno(), 4096)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                stop_feed.set()
                ff.terminate()
                try:
                    ff.wait(2)
                except Exception:
                    ff.kill()

    return Handler


def main():
    slot_id = int(sys.argv[1])
    base_dir = Path(sys.argv[2])
    worker = SlotWorker(slot_id, base_dir)
    if worker.sock_path.exists():
        worker.sock_path.unlink()
    worker.sock_path.parent.mkdir(parents=True, exist_ok=True)
    worker.start_engine()

    srv = UnixThreadingHTTPServer(str(worker.sock_path), make_handler(worker))
    os.chmod(worker.sock_path, 0o660)

    def _shutdown(*_):
        srv.shutdown()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        srv.serve_forever()
    finally:
        worker.stop_engine()
        if worker.sock_path.exists():
            worker.sock_path.unlink()


if __name__ == "__main__":
    main()
