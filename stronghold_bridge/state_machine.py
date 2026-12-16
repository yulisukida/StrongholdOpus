"""State machine, smoothing, and music director for Stronghold Protocol."""

from dataclasses import dataclass, field
import random
import time

from .config import AOE4_CIVS, BridgeConfig, DEFAULT_AGE_RULES

_LAYER_ORDER = {"exp": 0, "tens": 1, "tens_comb": 2, "tens_comb_rare": 3}


def age_for_round(round_num: int, cfg: BridgeConfig | None = None, *, include_battle: bool = False) -> int:
    rules = cfg.age_rules if cfg is not None else DEFAULT_AGE_RULES
    age = 1
    for a in (2, 3, 4):
        rule = rules.get(str(a), DEFAULT_AGE_RULES[str(a)])
        req_r = int(rule.get("round", 0))
        on_battle = bool(rule.get("on_battle", False))
        if req_r > 0 and round_num >= req_r and (include_battle or not on_battle):
            age = a
    return age


def age_for_shop(shop_level: int, cfg: BridgeConfig | None = None) -> int:
    rules = cfg.age_rules if cfg is not None else DEFAULT_AGE_RULES
    age = 1
    for a in (2, 3, 4):
        rule = rules.get(str(a), DEFAULT_AGE_RULES[str(a)])
        req_s = int(rule.get("shop_level", 0))
        if req_s > 0 and shop_level >= req_s:
            age = a
    return age


def enemy_count_to_intensity(count: float, cfg: BridgeConfig) -> float:
    if count <= 0:
        return 0.0
    max_e = max(1, int(cfg.enemy_max_for_full_intensity))
    ratio = min(1.0, float(count) / max_e)
    gamma = max(0.1, float(cfg.curve_gamma))
    base = max(0.0, min(10000.0, float(cfg.min_combat_intensity)))
    val = base + (10000.0 - base) * (ratio ** gamma)
    return max(0.0, min(10000.0, val))


@dataclass
class Observation:
    timestamp: float
    in_match: bool
    phase: str | None = None
    round_num: int | None = None
    shop_level: int | None = None
    factions: dict[str, int] | None = None
    enemy_count: int | None = None
    source: str = "ocr"
    ready_visible: bool = False
    boss_detected: bool = False


@dataclass
class DirectorAction:
    kind: str
    detail: dict = field(default_factory=dict)


@dataclass
class DirectorSnapshot:
    in_match: bool
    music_started: bool
    confirmed_phase: str | None
    confirmed_round: int
    confirmed_shop_level: int
    current_civ: str
    current_age: int
    current_playlist: int
    current_layer: str
    current_intensity: float
    smoothed_enemies: float
    boss_active: bool
    last_factions: dict[str, int]
    raw_phase: str | None
    raw_round: int | None
    raw_shop_level: int | None
    raw_enemy_count: int | None
    source: str


class StrongholdDirector:
    """Smoothly translates noisy game observations into AoE4Music actions."""

    def __init__(self, cfg: BridgeConfig):
        self.cfg = cfg
        self.reset_state()

    def _resolve_default_civ(self, exclude: str | None = None) -> str:
        dc = self.cfg.default_civ
        if dc == "random":
            pool = [k for k in AOE4_CIVS if k != exclude] or list(AOE4_CIVS)
            return random.choice(pool)
        if dc in AOE4_CIVS:
            return dc
        return "english"

    def reset_state(self) -> None:
        self.in_match = False
        self.music_started = False
        self.confirmed_phase: str | None = None
        self.confirmed_round: int = 1
        self.confirmed_shop_level: int = 1
        self.current_civ: str = self._resolve_default_civ()
        self.current_age: int = 1
        self.current_playlist: int = self.cfg.default_playlist
        self.current_layer: str = "exp"
        self.current_intensity: float = 0.0
        self.smoothed_enemies: float = 0.0
        self.boss_active: bool = False
        self.last_factions: dict[str, int] = {}

        self.raw_phase: str | None = None
        self.raw_round: int | None = None
        self.raw_shop_level: int | None = None
        self.raw_enemy_count: int | None = None
        self.last_source: str = "init"

        self._pending_phase: tuple[str | None, int] = (None, 0)
        self._pending_round: tuple[int | None, int] = (None, 0)
        self._pending_shop: tuple[int | None, int] = (None, 0)
        self._pending_civ: tuple[str | None, int] = (None, 0)

        self._battle_started_at: float | None = None
        self._battle_ended_at: float | None = None
        self._out_of_match_since: float | None = None
        self._saw_ready_this_prep: bool = False
        self._winddown_start_intensity: float = 0.0
        self._last_layer_change_at: float = 0.0
        self._last_rtpc_sent_at: float = 0.0

    def reset_match(self, stop_music: bool = False) -> list[DirectorAction]:
        was_started = self.music_started
        self.reset_state()
        if stop_music and was_started:
            return [DirectorAction("stop", {})]
        return []

    def snapshot(self) -> DirectorSnapshot:
        return DirectorSnapshot(
            in_match=self.in_match,
            music_started=self.music_started,
            confirmed_phase=self.confirmed_phase,
            confirmed_round=self.confirmed_round,
            confirmed_shop_level=self.confirmed_shop_level,
            current_civ=self.current_civ,
            current_age=self.current_age,
            current_playlist=self.current_playlist,
            current_layer=self.current_layer,
            current_intensity=self.current_intensity,
            smoothed_enemies=self.smoothed_enemies,
            boss_active=self.boss_active,
            last_factions=dict(self.last_factions),
            raw_phase=self.raw_phase,
            raw_round=self.raw_round,
            raw_shop_level=self.raw_shop_level,
            raw_enemy_count=self.raw_enemy_count,
            source=self.last_source,
        )

    def _confirm_round(self, r: int | None, allow_new_match: bool = False) -> bool:
        if r is None or not (1 <= r <= 15):
            self._pending_round = (None, 0)
            return False
        if r == self.confirmed_round:
            self._pending_round = (None, 0)
            return False

        # Detect new match: round drops back to 1 from round >= 3 ONLY during active prep with shop 1
        if r == 1 and self.confirmed_round >= 3:
            if not allow_new_match:
                self._pending_round = (None, 0)
                return False
            need = max(1, int(self.cfg.new_match_confirm_frames))
            prev_val, cnt = self._pending_round
            cnt = (cnt + 1) if prev_val == r else 1
            self._pending_round = (r, cnt)
            if cnt >= need:
                self._pending_round = (None, 0)
                return True
            return False

        # Reject downward drops within a match
        if r < self.confirmed_round:
            self._pending_round = (None, 0)
            return False

        # Large forward jump (> +2) requires new_match_confirm_frames
        need = (
            max(1, int(self.cfg.new_match_confirm_frames))
            if r > self.confirmed_round + 2
            else max(1, int(self.cfg.round_confirm_frames))
        )
        prev_val, cnt = self._pending_round
        cnt = (cnt + 1) if prev_val == r else 1
        self._pending_round = (r, cnt)
        if cnt >= need:
            self.confirmed_round = r
            self._pending_round = (None, 0)
        return False

    def _confirm_phase(self, phase: str | None, instant_battle: bool = False) -> str | None:
        if phase not in ("prep", "ready_wait", "battle"):
            self._pending_phase = (None, 0)
            return None
        if phase == self.confirmed_phase:
            self._pending_phase = (None, 0)
            return None
        if phase == "ready_wait" and (self.confirmed_phase != "prep" or not self._saw_ready_this_prep):
            self._pending_phase = (None, 0)
            return None
        need = 1 if ((phase == "ready_wait" and self.confirmed_phase == "prep" and self._saw_ready_this_prep) or (phase == "battle" and instant_battle)) else max(1, int(self.cfg.phase_confirm_frames))
        prev_val, cnt = self._pending_phase
        cnt = (cnt + 1) if prev_val == phase else 1
        self._pending_phase = (phase, cnt)
        if cnt >= need:
            old = self.confirmed_phase
            self.confirmed_phase = phase
            self._pending_phase = (None, 0)
            return old or "init"
        return None

    def _confirm_shop(self, lv: int | None) -> None:
        if lv is None or not (1 <= lv <= 6):
            self._pending_shop = (None, 0)
            return
        if lv <= self.confirmed_shop_level:
            self._pending_shop = (None, 0)
            return
        need = (
            max(1, min(1, int(self.cfg.shop_level_confirm_frames)))
            if lv == self.confirmed_shop_level + 1
            else max(2, int(self.cfg.shop_level_confirm_frames))
        )
        prev_val, cnt = self._pending_shop
        cnt = (cnt + 1) if prev_val == lv else 1
        self._pending_shop = (lv, cnt)
        if cnt >= need:
            self.confirmed_shop_level = lv
            self._pending_shop = (None, 0)

    def _pick_faction_civ(self, factions: dict[str, int] | None) -> str | None:
        if not factions:
            self._pending_civ = (None, 0)
            return None
        valid = {
            f: int(c)
            for f, c in factions.items()
            if f in self.cfg.faction_map and int(c) > 0
        }
        if not valid:
            self._pending_civ = (None, 0)
            return None
        self.last_factions = valid
        max_c = max(valid.values())
        leaders = [f for f, c in valid.items() if c == max_c]
        if len(leaders) != 1:
            # Tie rule: keep current playing civ unchanged
            self._pending_civ = (None, 0)
            return None
        target_civ = self.cfg.faction_map[leaders[0]]
        if target_civ == self.current_civ and self.music_started:
            self._pending_civ = (None, 0)
            return None
        need = max(1, int(self.cfg.faction_confirm_frames))
        prev_val, cnt = self._pending_civ
        cnt = (cnt + 1) if prev_val == target_civ else 1
        self._pending_civ = (target_civ, cnt)
        if cnt >= need:
            self._pending_civ = (None, 0)
            return target_civ
        return None

    def apply_mapping_change(self) -> list[DirectorAction]:
        valid = {
            f: int(c)
            for f, c in self.last_factions.items()
            if f in self.cfg.faction_map and int(c) > 0
        }
        if valid:
            max_c = max(valid.values())
            leaders = [f for f, c in valid.items() if c == max_c]
            mapped = [self.cfg.faction_map[f] for f in leaders]
            if len(leaders) == 1:
                target_civ = mapped[0]
            elif self.current_civ in mapped:
                target_civ = self.current_civ
            else:
                target_civ = mapped[0]
        else:
            target_civ = self._resolve_default_civ(
                exclude=self.current_civ if self.cfg.default_civ == "random" else None
            )

        if target_civ != self.current_civ:
            self.current_civ = target_civ
            self._pending_civ = (None, 0)
            if self.music_started:
                return [
                    DirectorAction(
                        "start_civ",
                        {
                            "civ": self.current_civ,
                            "age": self.current_age,
                            "layer": self.current_layer,
                            "intensity": self.current_intensity,
                            "playlist": self.cfg.default_playlist,
                        },
                    )
                ]
        return []

    def _target_layer_for_intensity(self, intensity: float, now: float) -> str:
        t_tens = float(self.cfg.tens_threshold)
        t_comb = float(self.cfg.comb_threshold)
        t_rare = float(self.cfg.rare_threshold)
        hyst = max(0.0, float(self.cfg.layer_hysteresis))

        if intensity >= t_rare:
            raw_layer = "tens_comb_rare"
        elif intensity >= t_comb:
            raw_layer = "tens_comb"
        elif intensity >= t_tens:
            raw_layer = "tens"
        else:
            raw_layer = "exp"

        cur_rank = _LAYER_ORDER.get(self.current_layer, 0)
        new_rank = _LAYER_ORDER.get(raw_layer, 0)
        if new_rank >= cur_rank:
            return raw_layer

        # Downgrading requires hysteresis margin + cooldown
        if now - self._last_layer_change_at < float(self.cfg.layer_cooldown_sec):
            return self.current_layer
        thresholds = {1: t_tens, 2: t_comb, 3: t_rare}
        if intensity <= thresholds.get(cur_rank, 0.0) - hyst:
            return raw_layer
        return self.current_layer

    def update(self, obs: Observation) -> list[DirectorAction]:
        now = obs.timestamp if obs.timestamp else time.monotonic()
        self.raw_phase = obs.phase
        self.raw_round = obs.round_num
        self.raw_shop_level = obs.shop_level
        self.raw_enemy_count = obs.enemy_count
        self.last_source = obs.source

        if not obs.in_match:
            if self.music_started or self.in_match:
                limit = (
                    float(self.cfg.lobby_stop_sec)
                    if (obs.phase == "lobby" or obs.source == "no_window")
                    else float(self.cfg.out_of_match_stop_sec)
                )
                if self._out_of_match_since is None:
                    self._out_of_match_since = now
                elif (now - self._out_of_match_since) >= limit:
                    return self.reset_match(stop_music=True)
            return []

        self._out_of_match_since = None
        self.in_match = True
        actions: list[DirectorAction] = []

        ready_vis = obs.ready_visible or (obs.source == "sim" and obs.phase == "prep")
        if obs.phase == "prep" and ready_vis:
            self._saw_ready_this_prep = True
        elif obs.phase == "battle":
            self._saw_ready_this_prep = False
        allow_new_match = (obs.phase == "prep" and ready_vis and obs.shop_level == 1)

        # 1. Round confirmation (may trigger new match reset)
        new_match = self._confirm_round(obs.round_num, allow_new_match=allow_new_match)
        if new_match:
            self.reset_state()
            self.in_match = True
            self.confirmed_round = 1
            self.confirmed_phase = obs.phase if obs.phase in ("prep", "battle") else "prep"

        # 2. Phase confirmation (instant ready_wait & instant battle entry when enemy counter is visible)
        phase_changed_from = self._confirm_phase(obs.phase, instant_battle=(obs.enemy_count is not None))
        if self.confirmed_phase == "battle" and phase_changed_from != "battle" and phase_changed_from is not None:
            self._battle_started_at = now
        if phase_changed_from in ("battle", "ready_wait") and self.confirmed_phase == "prep":
            self._battle_started_at = None
            self._battle_ended_at = now
            self._winddown_start_intensity = self.current_intensity
            self.smoothed_enemies = 0.0
            self.boss_active = False
            if not ready_vis:
                self._saw_ready_this_prep = False

        # 3. Shop level confirmation (prep only)
        if self.confirmed_phase in ("prep", None):
            self._confirm_shop(obs.shop_level)

        # 4. Auto-start music if not started yet
        if not self.music_started and self.cfg.auto_start_on_match:
            initial_civ = self._pick_faction_civ(obs.factions) or self.current_civ
            if initial_civ not in AOE4_CIVS:
                initial_civ = self._resolve_default_civ()
            self.current_civ = initial_civ
            self.current_age = max(
                1,
                age_for_round(self.confirmed_round, self.cfg, include_battle=False),
                age_for_shop(self.confirmed_shop_level, self.cfg),
            )
            self.current_layer = "exp"
            self.current_intensity = 0.0
            self.music_started = True
            actions.append(
                DirectorAction(
                    "start_civ",
                    {
                        "civ": self.current_civ,
                        "age": self.current_age,
                        "layer": "exp",
                        "intensity": 0.0,
                        "playlist": self.cfg.default_playlist,
                    },
                )
            )

        # 5. Prep-only faction -> civ switching (strictly requires 准备就绪 visible)
        if self.confirmed_phase == "prep" and ready_vis:
            new_civ = self._pick_faction_civ(obs.factions)
            if new_civ and new_civ != self.current_civ:
                self.current_civ = new_civ
                self.current_layer = "exp"
                self.current_intensity = 0.0
                self._battle_ended_at = None
                self.music_started = True
                actions.append(
                    DirectorAction(
                        "start_civ",
                        {
                            "civ": self.current_civ,
                            "age": self.current_age,
                            "layer": "exp",
                            "intensity": 0.0,
                            "playlist": self.cfg.default_playlist,
                        },
                    )
                )

        # 6. Age progression (monotonic within match; in-combat age-ups trigger below)
        boss_now = (
            self.confirmed_phase == "battle"
            and (self.confirmed_round in self.cfg.boss_rounds or obs.boss_detected)
        )
        self.boss_active = boss_now
        target_age = max(
            self.current_age,
            age_for_round(self.confirmed_round, self.cfg, include_battle=False),
            age_for_shop(self.confirmed_shop_level, self.cfg),
        )
        if target_age > self.current_age:
            from_age = self.current_age
            self.current_age = target_age
            if self.music_started:
                actions.append(
                    DirectorAction(
                        "advance_age",
                        {
                            "civ": self.current_civ,
                            "from_age": from_age,
                            "to_age": target_age,
                            "layer": self.current_layer,
                            "intensity": self.current_intensity,
                            "playlist": self.cfg.default_playlist,
                        },
                    )
                )

        if not self.music_started:
            return actions

        # 7. Phase & combat intensity control
        if self.confirmed_phase == "prep":
            if self.current_layer != "exp":
                self.current_layer = "exp"
                self._last_layer_change_at = now
                actions.append(
                    DirectorAction(
                        "set_layer",
                        {
                            "civ": self.current_civ,
                            "age": self.current_age,
                            "playlist": self.cfg.default_playlist,
                            "layer": "exp",
                        },
                    )
                )
            grace = max(0.0, float(self.cfg.battle_end_grace_sec))
            if self._battle_ended_at is not None and grace > 0.0:
                elapsed = max(0.0, now - self._battle_ended_at)
                if elapsed < grace:
                    target_int = self._winddown_start_intensity * (1.0 - elapsed / grace)
                else:
                    target_int = 0.0
                    self._battle_ended_at = None
            else:
                target_int = 0.0
                self._battle_ended_at = None

            if target_int == 0.0 and self.current_intensity != 0.0:
                self.current_intensity = 0.0
                self._last_rtpc_sent_at = now
                actions.append(DirectorAction("set_intensity", {"value": 0.0}))
            elif (
                target_int > 0.0
                and abs(target_int - self.current_intensity) >= float(self.cfg.rtpc_min_delta)
                and (now - self._last_rtpc_sent_at) >= float(self.cfg.rtpc_min_interval_sec)
            ):
                self.current_intensity = target_int
                self._last_rtpc_sent_at = now
                actions.append(DirectorAction("set_intensity", {"value": round(target_int, 1)}))

        elif self.confirmed_phase == "ready_wait":
            self._battle_ended_at = None
            if self.current_layer != "tens":
                self.current_layer = "tens"
                self._last_layer_change_at = now
                actions.append(
                    DirectorAction(
                        "set_layer",
                        {
                            "civ": self.current_civ,
                            "age": self.current_age,
                            "playlist": self.cfg.default_playlist,
                            "layer": "tens",
                        },
                    )
                )
            if self.current_intensity != 2500.0:
                self.current_intensity = 2500.0
                self._last_rtpc_sent_at = now
                actions.append(DirectorAction("set_intensity", {"value": 2500.0}))

        elif self.confirmed_phase == "battle":
            self._battle_ended_at = None
            if self._battle_started_at is None:
                self._battle_started_at = now
            if boss_now:
                target_layer = "tens_comb_rare"
                target_int = 10000.0
            else:
                if obs.enemy_count is not None and obs.enemy_count >= 0:
                    alpha = max(0.05, min(1.0, float(self.cfg.enemy_ema_alpha)))
                    if self.smoothed_enemies <= 0.0:
                        self.smoothed_enemies = float(obs.enemy_count)
                    else:
                        self.smoothed_enemies = (
                            alpha * float(obs.enemy_count)
                            + (1.0 - alpha) * self.smoothed_enemies
                        )
                if (now - self._battle_started_at) < float(self.cfg.battle_intro_sec):
                    target_layer = "tens_comb"
                    target_int = 4100.0
                else:
                    target_int = max(
                        float(self.cfg.min_combat_intensity),
                        enemy_count_to_intensity(self.smoothed_enemies, self.cfg),
                    )
                    target_layer = self._target_layer_for_intensity(target_int, now)
                    if target_layer == "exp":
                        target_layer = "tens_comb"

            if target_layer != self.current_layer:
                self.current_layer = target_layer
                self._last_layer_change_at = now
                actions.append(
                    DirectorAction(
                        "set_layer",
                        {
                            "civ": self.current_civ,
                            "age": self.current_age,
                            "playlist": self.cfg.default_playlist,
                            "layer": target_layer,
                        },
                    )
                )

            snap_max = target_int >= 9999.0 and self.current_intensity < 9999.0
            snap_zero = target_int <= 0.0 and self.current_intensity > 0.0
            delta_ok = abs(target_int - self.current_intensity) >= float(self.cfg.rtpc_min_delta)
            time_ok = (now - self._last_rtpc_sent_at) >= float(self.cfg.rtpc_min_interval_sec)
            if snap_max or snap_zero or (delta_ok and time_ok):
                self.current_intensity = target_int
                self._last_rtpc_sent_at = now
                actions.append(DirectorAction("set_intensity", {"value": round(target_int, 1)}))

            # In-combat Age-Up triggers (e.g. default Round 9 -> Age 3, Round 15 -> Age 4)
            if obs.enemy_count is not None:
                battle_age = age_for_round(self.confirmed_round, self.cfg, include_battle=True)
                if battle_age > self.current_age:
                    from_age = self.current_age
                    self.current_age = battle_age
                    actions.append(
                        DirectorAction(
                            "advance_age",
                            {
                                "civ": self.current_civ,
                                "from_age": from_age,
                                "to_age": battle_age,
                                "layer": self.current_layer,
                                "intensity": self.current_intensity,
                                "playlist": self.cfg.default_playlist,
                            },
                        )
                    )

        return actions
