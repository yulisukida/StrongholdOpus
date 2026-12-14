"""Built-in Windows audio player for live cloud HTTP MP3 streams using miniaudio."""

import threading
import time
import urllib.request

import miniaudio
import numpy as np


def list_playback_devices() -> list[dict]:
    """Return Windows playback devices from miniaudio."""
    out = [{"id": "default", "mode": "default", "device_id": None, "name": "系统默认设备", "is_default": True}]
    try:
        devs = miniaudio.Devices().get_playbacks()
        for idx, d in enumerate(devs):
            out.append(
                {
                    "id": f"ma:{idx}",
                    "mode": "miniaudio",
                    "device_id": d["id"],
                    "name": d.get("name", f"Device {idx}"),
                    "is_default": bool(d.get("isDefault", False)),
                }
            )
    except Exception:
        pass
    return out


class _HttpByteQueue(miniaudio.StreamableSource):
    """Thread-safe bounded byte queue fed by an HTTP audio stream."""

    def __init__(self, url: str, stop_event: threading.Event):
        self.url = url
        self.stop_event = stop_event
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._eof = False
        self._feeder = threading.Thread(target=self._run_feed, daemon=True)
        self._feeder.start()

    def _run_feed(self) -> None:
        while not self.stop_event.is_set():
            try:
                with urllib.request.urlopen(self.url, timeout=15) as resp:
                    while not self.stop_event.is_set():
                        chunk = resp.read(4096)
                        if not chunk:
                            break
                        with self._cv:
                            # Cap buffer at ~512 KB (~21s of 192k MP3) to keep latency low
                            if len(self._buf) > 524288:
                                del self._buf[: len(self._buf) - 262144]
                            self._buf.extend(chunk)
                            self._cv.notify_all()
            except Exception:
                if self.stop_event.is_set():
                    break
                time.sleep(0.6)
        with self._cv:
            self._eof = True
            self._cv.notify_all()

    def wait_ready(self, min_bytes: int = 4096, timeout: float = 10.0) -> bool:
        with self._cv:
            deadline = time.monotonic() + timeout
            while len(self._buf) < min_bytes and not self._eof and not self.stop_event.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cv.wait(rem)
            return len(self._buf) > 0

    def read(self, num_bytes: int) -> bytes:
        with self._cv:
            deadline = time.monotonic() + 5.0
            while len(self._buf) == 0 and not self._eof and not self.stop_event.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cv.wait(rem)
            if len(self._buf) == 0:
                return b""
            n = min(num_bytes, len(self._buf))
            data = bytes(self._buf[:n])
            del self._buf[:n]
            return data

    def seek(self, offset: int, origin: miniaudio.SeekOrigin) -> bool:
        return False


class RemoteAudioPlayer:
    """Streams live HTTP MP3 audio to a selected Windows playback device."""

    def __init__(self):
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._device: miniaudio.PlaybackDevice | None = None
        self._source: _HttpByteQueue | None = None
        self._url: str = ""
        self._device_id = None
        self._volume_gain: float = 0.75
        self._frames_played: int = 0
        self._last_rms: float = 0.0

    @property
    def frames_played(self) -> int:
        return self._frames_played

    @property
    def last_rms(self) -> float:
        return self._last_rms

    def set_volume(self, volume_pct: int) -> None:
        self._volume_gain = max(0.0, min(1.5, float(volume_pct) / 100.0))

    def set_device(self, device_id) -> None:
        with self._lock:
            self._device_id = device_id
            url = self._url
        if url:
            self.start(url, device_id=device_id)

    def start(self, stream_url: str, device_id=None) -> None:
        self.stop()
        with self._lock:
            self._url = stream_url
            if device_id is not None:
                self._device_id = device_id
            self._stop_event = threading.Event()
            self._frames_played = 0
            src = _HttpByteQueue(stream_url, self._stop_event)
            self._source = src
            threading.Thread(target=self._start_playback_when_ready, args=(src, self._device_id, self._stop_event), daemon=True).start()

    def _start_playback_when_ready(self, src: _HttpByteQueue, device_id, stop_evt: threading.Event) -> None:
        while not stop_evt.is_set():
            if src.wait_ready(2048, timeout=1.0):
                break
        if stop_evt.is_set():
            return
        dev = miniaudio.PlaybackDevice(
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=2,
            sample_rate=48000,
            device_id=device_id,
        )
        with self._lock:
            if stop_evt.is_set():
                dev.close()
                return
            self._device = dev

        def _pcm_stream():
            stream = miniaudio.stream_any(
                src,
                source_format=miniaudio.FileFormat.MP3,
                output_format=miniaudio.SampleFormat.SIGNED16,
                nchannels=2,
                sample_rate=48000,
            )
            req_frames = yield b""
            while not stop_evt.is_set():
                try:
                    pcm = stream.send(req_frames)
                except StopIteration:
                    break
                except Exception:
                    req_frames = yield b""
                    continue
                samples = np.frombuffer(pcm, dtype=np.int16)
                n_samples = len(samples)
                if n_samples > 0:
                    self._frames_played += n_samples // 2
                    self._last_rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2)))
                gain = self._volume_gain
                if abs(gain - 1.0) > 1e-3 and n_samples > 0:
                    out = np.clip(samples.astype(np.float32) * gain, -32768.0, 32767.0).astype(np.int16).tobytes()
                    req_frames = yield out
                else:
                    req_frames = yield pcm

        gen = _pcm_stream()
        next(gen)
        dev.start(gen)

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            dev = self._device
            self._device = None
            self._source = None
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass
