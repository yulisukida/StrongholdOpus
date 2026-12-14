"""HTTP client for the AoE4Music Wwise player (127.0.0.1:8765)."""

from http.client import HTTPConnection
import json

from .config import AOE4_CIVS, BUNDLE_DIR, ROOT_DIR

_CAT = json.loads(((BUNDLE_DIR / "audio_catalog.json") if (BUNDLE_DIR / "audio_catalog.json").is_file() else (ROOT_DIR / "audio_catalog.json")).read_text(encoding="utf8"))
_AVAIL = json.loads(((BUNDLE_DIR / "availability.json") if (BUNDLE_DIR / "availability.json").is_file() else (ROOT_DIR / "availability.json")).read_text(encoding="utf8"))

_LAYER_FALLBACKS = {
    "tens_comb_rare": ["tens_comb_rare", "tens_comb", "comb", "tens", "exp"],
    "tens_comb": ["tens_comb", "comb", "tens", "exp"],
    "comb": ["comb", "tens_comb", "tens", "exp"],
    "tens": ["tens", "exp"],
    "exp": ["exp"],
}


class AoE4PlayerClient:
    """Sends Wwise music commands to AoE4Music without touching user volume."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8765, dry_run: bool = False):
        self.host = host
        self.port = int(port)
        self.dry_run = dry_run
        self.history: list[tuple[str, dict]] = []

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        if self.dry_run:
            self.history.append((path, dict(payload or {})))
            return {"ok": True, "dry_run": True}
        conn = HTTPConnection(self.host, self.port, timeout=2.0)
        try:
            headers = {"Host": f"{self.host}:{self.port}"}
            body = None
            if method == "POST":
                headers["Content-Type"] = "application/json"
                body = json.dumps(payload or {}, allow_nan=False)
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            data = json.loads(raw) if raw else {}
            if resp.status != 200 or not data.get("ok"):
                raise RuntimeError(f"{path} failed ({resp.status}): {data}")
            return data
        finally:
            conn.close()

    def ping(self) -> bool:
        if self.dry_run:
            return True
        try:
            res = self._request("GET", "/devices")
            return bool(res.get("ok"))
        except Exception:
            return False

    def resolve_playlist(self, civ: str, age: int, preferred: int = 1) -> int:
        lists = _AVAIL["civs"].get(civ, {}).get(str(age), {}).get("lists", {})
        if not lists:
            return 1
        if str(preferred) in lists:
            return int(preferred)
        return int(sorted(lists.keys(), key=int)[0])

    def resolve_layer(self, civ: str, age: int, playlist: int, target_layer: str) -> str:
        layers = (
            _AVAIL["civs"]
            .get(civ, {})
            .get(str(age), {})
            .get("lists", {})
            .get(str(playlist), {})
            .get("layers", [])
        )
        if not layers:
            return "exp"
        for candidate in _LAYER_FALLBACKS.get(target_layer, [target_layer, "exp"]):
            if candidate in layers:
                return candidate
        return layers[0]

    def _post_event(self, name: str) -> dict:
        return self._request("POST", "/event", {"id": _CAT["events"][name]["id"]})

    def _post_state(self, group: str, value: str) -> dict:
        g = _CAT["states"][group]
        return self._request(
            "POST", "/state", {"group_id": g["id"], "state_id": g["values"][value]}
        )

    def _post_switch(self, group: str, value: str) -> dict:
        g = _CAT["switches"][group]
        return self._request(
            "POST", "/switch", {"group_id": g["id"], "switch_id": g["values"][value]}
        )

    def _post_rtpc(self, name: str, value: float) -> dict:
        return self._request(
            "POST", "/rtpc", {"id": _CAT["parameters"][name], "value": float(value)}
        )

    def start_civ(
        self,
        civ: str,
        age: int = 1,
        layer: str = "exp",
        intensity: float = 0.0,
        playlist: int = 1,
    ) -> int:
        pl = self.resolve_playlist(civ, age, playlist)
        resolved_layer = self.resolve_layer(civ, age, pl, layer)
        code = AOE4_CIVS[civ][2]
        self.stop()
        self._post_state("game_flow_states", "Gameplay")
        self._post_state("game_mode", "mp")
        self._post_switch("mus_civs", code)
        self._post_rtpc("mus_playlist_select", pl)
        self._post_state("age_state", f"age_{age}")
        self._post_state("mus_layers_state", resolved_layer)
        self._post_rtpc("music_combat_intensity", max(0.0, min(10000.0, float(intensity))))
        self._post_event(f"mus_core_event_play_{civ}")
        return pl

    def advance_age(
        self,
        civ: str,
        from_age: int,
        to_age: int,
        layer: str = "exp",
        intensity: float = 0.0,
        playlist: int = 1,
    ) -> int:
        pl = self.resolve_playlist(civ, to_age, playlist)
        if to_age == from_age + 1:
            if pl != playlist:
                self._post_rtpc("mus_playlist_select", pl)
            self._post_event(f"mus_shared_set_state_age{to_age}")
            return pl
        return self.start_civ(civ, age=to_age, layer=layer, intensity=intensity, playlist=pl)

    def set_layer(self, civ: str, age: int, playlist: int, layer: str) -> str:
        resolved = self.resolve_layer(civ, age, playlist, layer)
        self._post_event(f"mus_combat_intensity_state_{resolved}")
        return resolved

    def set_intensity(self, value: float) -> float:
        clamped = max(0.0, min(10000.0, float(value)))
        self._post_rtpc("music_combat_intensity", clamped)
        return clamped

    def stop(self) -> dict:
        return self._request("POST", "/stop", {})

    def get_devices(self) -> dict:
        if self.dry_run:
            return {"ok": True, "current": "default", "devices": [], "lan": {"active": False, "url": ""}}
        return self._request("GET", "/devices")

    def set_output(self, mode: str, device_id: int = 0) -> dict:
        return self._request("POST", "/output", {"mode": mode, "device_id": int(device_id)})

    def set_volume(self, vol_percent: int) -> None:
        v = max(0, min(150, int(vol_percent)))
        self._post_rtpc("musicvolume", min(100, v))
        self._request("POST", "/gain", {"value": round(max(1.0, v / 100.0), 4)})
