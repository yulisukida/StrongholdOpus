"""Configuration, faction-to-civilization mapping, and persistence."""

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import secrets
import sys

APP_VERSION = "1.3.0"
TELEMETRY_SERVER_URL = "http://35.220.132.245:8780"

FROZEN = getattr(sys, "frozen", False)
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent.parent
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR)).resolve()
ROOT_DIR = APP_DIR
CONFIG_PATH = APP_DIR / "stronghold_bridge_config.json"

FACTIONS = [
    "乌萨斯",
    "炎",
    "维多利亚",
    "莱塔尼亚",
    "萨尔贡",
    "卡西米尔",
    "谢拉格",
    "叙拉古",
    "伊比利亚",
    "阿戈尔",
]

DEFAULT_FACTION_MAP = {
    "乌萨斯": "rus",
    "炎": "chinese",
    "维多利亚": "english",
    "莱塔尼亚": "hre",
    "萨尔贡": "abbasid",
    "卡西米尔": "french",
    "谢拉格": "mongols",
    "叙拉古": "byzantine",
    "伊比利亚": "ottoman",
    "阿戈尔": "japanese",
}

DEFAULT_AGE_RULES = {
    "2": {"round": 4, "on_battle": False, "shop_level": 3},
    "3": {"round": 9, "on_battle": True, "shop_level": 5},
    "4": {"round": 15, "on_battle": True, "shop_level": 6},
}


def normalize_age_rules(raw: dict | None) -> dict[str, dict[str, int | bool]]:
    out: dict[str, dict[str, int | bool]] = {}
    src = raw if isinstance(raw, dict) else {}
    for age_key, defaults in DEFAULT_AGE_RULES.items():
        item = src.get(age_key)
        if not isinstance(item, dict):
            item = {}
        try:
            r_val = int(item.get("round", defaults["round"]))
        except (TypeError, ValueError):
            r_val = int(defaults["round"])
        try:
            s_val = int(item.get("shop_level", defaults["shop_level"]))
        except (TypeError, ValueError):
            s_val = int(defaults["shop_level"])
        out[age_key] = {
            "round": max(0, min(15, r_val)),
            "on_battle": bool(item.get("on_battle", defaults["on_battle"])),
            "shop_level": max(0, min(6, s_val)),
        }
    return out

AOE4_CIVS = {
    "english": ("英格兰", "English", "eng"),
    "chinese": ("中国", "Chinese", "chi"),
    "french": ("法兰西", "French", "fre"),
    "hre": ("神圣罗马帝国", "Holy Roman Empire", "hre"),
    "mongols": ("蒙古", "Mongols", "mon"),
    "rus": ("罗斯", "Rus", "rus"),
    "abbasid": ("阿拔斯王朝", "Abbasid", "abb"),
    "sultanate": ("德里苏丹国", "Delhi Sultanate", "sul"),
    "ottoman": ("奥斯曼", "Ottomans", "ott"),
    "malian": ("马里", "Malians", "mal"),
    "byzantine": ("拜占庭", "Byzantines", "byz"),
    "japanese": ("日本", "Japanese", "jpn"),
    "jin": ("金", "Jin", "jin"),
    "scots": ("苏格兰", "Scots", "sco"),
    "viking": ("维京", "Vikings", "vik"),
}

DEFAULT_REGIONS = {
    "round": [435, 14, 100, 42],
    "phase_banner": [555, 10, 175, 48],
    "ready_btn": [1115, 85, 155, 55],
    "upgrade_area": [0, 636, 507, 66],
    "factions": [300, 110, 680, 36],
    "enemy_count": [450, 10, 310, 52],
    "battlefield": [140, 60, 1020, 450],
    "overlay_title": [140, 15, 520, 75],
}


@dataclass
class BridgeConfig:
    player_host: str = "127.0.0.1"
    player_port: int = 8765
    ingest_enabled: bool = True
    ingest_port: int = 8767
    window_title: str = "明日方舟"
    background_capture: bool = True
    screenbot_templates_dir: str = r"C:\Users\win11\screenbot_v2\templates"
    faction_map: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_FACTION_MAP))
    default_civ: str = "english"
    auto_start_on_match: bool = True
    default_playlist: int = 1
    boss_rounds: list[int] = field(default_factory=lambda: [14, 15])
    age_rules: dict[str, dict[str, int | bool]] = field(
        default_factory=lambda: normalize_age_rules(None)
    )

    # Combat intensity curve & layer thresholds
    enemy_max_for_full_intensity: int = 20
    curve_gamma: float = 0.85
    min_combat_intensity: int = 3600
    tens_threshold: int = 1000
    comb_threshold: int = 3500
    rare_threshold: int = 7200
    layer_hysteresis: int = 450

    # Smoothing & anti-jitter
    poll_interval_ms: int = 250
    phase_confirm_frames: int = 2
    round_confirm_frames: int = 2
    new_match_confirm_frames: int = 3
    shop_level_confirm_frames: int = 1
    faction_confirm_frames: int = 2
    enemy_ema_alpha: float = 0.45
    battle_intro_sec: float = 5.0
    battle_end_grace_sec: float = 2.5
    out_of_match_stop_sec: float = 45.0
    lobby_stop_sec: float = 3.0
    layer_cooldown_sec: float = 2.0
    rtpc_min_delta: int = 250
    rtpc_min_interval_sec: float = 0.4

    # Built-in AoE4 engine & audio
    engine_mode: str = "local"
    cloud_server_url: str = "http://35.220.132.245:8780"
    client_id: str = ""
    audio_dir: str = ""
    wrapper_exe: str = ""
    auto_start_engine: bool = True
    volume: int = 75

    # OCR capture & regions (1280x720 reference client basis)
    config_version: int = 4
    screencap_method: str = "FramePool"
    save_draw: bool = True
    save_draw_interval_sec: float = 1.0
    max_debug_frames: int = 120
    enemy_mode: str = "ocr_total_slash"
    regions: dict[str, list[int]] = field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_REGIONS.items()}
    )

    @classmethod
    def load(cls, path: Path | None = None) -> "BridgeConfig":
        target = Path(path) if path else CONFIG_PATH
        cfg = cls()
        if not target.is_file():
            return cfg
        try:
            raw = json.loads(target.read_text(encoding="utf8"))
        except (OSError, ValueError):
            return cfg
        if not isinstance(raw, dict):
            return cfg
        for k, v in raw.items():
            if not hasattr(cfg, k):
                continue
            if k == "faction_map" and isinstance(v, dict):
                merged = dict(DEFAULT_FACTION_MAP)
                for fk, fv in v.items():
                    if fk in merged and fv in AOE4_CIVS:
                        merged[fk] = fv
                cfg.faction_map = merged
            elif k == "regions" and isinstance(v, dict):
                merged_reg = {rk: list(rv) for rk, rv in DEFAULT_REGIONS.items()}
                for rk, rv in v.items():
                    if isinstance(rv, list) and len(rv) == 4:
                        merged_reg[rk] = [int(x) for x in rv]
                cfg.regions = merged_reg
            elif k == "boss_rounds" and isinstance(v, list):
                cfg.boss_rounds = [int(x) for x in v]
            elif k == "age_rules" and isinstance(v, dict):
                cfg.age_rules = normalize_age_rules(v)
            else:
                setattr(cfg, k, v)
        if cfg.default_civ != "random" and cfg.default_civ not in AOE4_CIVS:
            cfg.default_civ = "english"
        if not cfg.client_id:
            cfg.client_id = secrets.token_hex(8)
            try:
                cfg.save(target)
            except OSError:
                pass
        loaded_ver = int(raw.get("config_version", 1))
        if loaded_ver < 2:
            if cfg.regions.get("factions") == [0, 110, 260, 460]:
                cfg.regions["factions"] = list(DEFAULT_REGIONS["factions"])
            if cfg.enemy_mode == "ocr_number":
                cfg.enemy_mode = "ocr_total_slash"
            if cfg.min_combat_intensity == 1500:
                cfg.min_combat_intensity = 3600
            if cfg.enemy_max_for_full_intensity == 15:
                cfg.enemy_max_for_full_intensity = 20
            if cfg.poll_interval_ms == 500:
                cfg.poll_interval_ms = 250
            if cfg.shop_level_confirm_frames == 2:
                cfg.shop_level_confirm_frames = 1
            cfg.config_version = 2
            try:
                cfg.save(target)
            except OSError:
                pass
        if loaded_ver < 3:
            if cfg.regions.get("enemy_count") == [540, 10, 220, 52]:
                cfg.regions["enemy_count"] = list(DEFAULT_REGIONS["enemy_count"])
            cfg.config_version = 3
            try:
                cfg.save(target)
            except OSError:
                pass
        if loaded_ver < 4:
            if cfg.out_of_match_stop_sec <= 20.0:
                cfg.out_of_match_stop_sec = 45.0
            cfg.config_version = 4
            try:
                cfg.save(target)
            except OSError:
                pass
        return cfg

    def save(self, path: Path | None = None) -> None:
        target = Path(path) if path else CONFIG_PATH
        target.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2),
            encoding="utf8",
        )
