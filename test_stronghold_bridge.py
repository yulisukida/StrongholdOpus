"""Comprehensive tests for Stronghold Protocol <-> AoE4Music bridge."""

from http.client import HTTPConnection
import json
from pathlib import Path
import queue
import socket
import subprocess
import tempfile
import time
import tkinter as tk

import cv2
import numpy as np

from stronghold_bridge.config import BridgeConfig, DEFAULT_AGE_RULES, DEFAULT_FACTION_MAP
from stronghold_bridge.engine_manager import AoE4EngineManager
from stronghold_bridge.gui import StrongholdBridgeApp
from stronghold_bridge.ingest_server import IngestServer
from stronghold_bridge.maa_engine import (
    DebugDrawRecorder,
    MaaStrongholdRecognizer,
    SAVE_DRAW_DIR,
    VISION_DIR,
    imread_unicode,
    parse_enemy_text,
)
from stronghold_bridge.player_client import AoE4PlayerClient
from stronghold_bridge.state_machine import (
    Observation,
    StrongholdDirector,
    age_for_round,
    age_for_shop,
)


def test_config_and_mapping():
    cfg = BridgeConfig()
    assert cfg.faction_map == DEFAULT_FACTION_MAP
    assert cfg.age_rules == DEFAULT_AGE_RULES
    assert cfg.age_rules["3"] == {"round": 9, "on_battle": True, "shop_level": 5}
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "cfg.json"
        cfg.faction_map["炎"] = "byzantine"
        cfg.age_rules["3"] = {"round": 8, "on_battle": False, "shop_level": 5}
        cfg.save(p)
        loaded = BridgeConfig.load(p)
        assert loaded.faction_map["炎"] == "byzantine"
        assert loaded.faction_map["乌萨斯"] == "rus"
        assert loaded.age_rules["3"] == {"round": 8, "on_battle": False, "shop_level": 5}
    print("PASS: config & mapping")


def test_state_machine_rules():
    assert [age_for_round(r, include_battle=False) for r in (1, 3, 4, 7, 8, 9, 12, 15)] == [1, 1, 2, 2, 2, 2, 2, 2]
    assert [age_for_round(r, include_battle=True) for r in (1, 3, 4, 7, 8, 9, 14, 15)] == [1, 1, 2, 2, 2, 3, 3, 4]
    assert [age_for_shop(s) for s in (1, 2, 3, 4, 5, 6)] == [1, 1, 2, 2, 3, 4]

    cfg = BridgeConfig(
        phase_confirm_frames=2,
        round_confirm_frames=2,
        new_match_confirm_frames=3,
        shop_level_confirm_frames=2,
        faction_confirm_frames=2,
        battle_end_grace_sec=0.0,
        layer_cooldown_sec=0.0,
    )
    d = StrongholdDirector(cfg)

    # 1. Prep start: 炎=4 leads -> chinese after 2 confirm frames (requires ready_visible=True)
    acts1 = d.update(Observation(1.0, True, "prep", 1, 1, {"炎": 4, "乌萨斯": 2}, ready_visible=True))
    assert any(a.kind == "start_civ" for a in acts1)
    acts2 = d.update(Observation(1.5, True, "prep", 1, 1, {"炎": 4, "乌萨斯": 2}, ready_visible=True))
    assert any(a.kind == "start_civ" and a.detail["civ"] == "chinese" for a in acts2)
    assert d.current_civ == "chinese"
    assert d.confirmed_phase == "prep"

    # 2. Tie keeps current playing civ (chinese)
    d.update(Observation(2.0, True, "prep", 1, 1, {"炎": 4, "乌萨斯": 4}))
    d.update(Observation(2.5, True, "prep", 1, 1, {"炎": 4, "乌萨斯": 4}))
    assert d.current_civ == "chinese"

    # 3. Single-frame round spike (1 -> 12) is rejected
    d.update(Observation(3.0, True, "prep", 12, 1, {"炎": 4}))
    assert d.confirmed_round == 1
    assert d.current_age == 1

    # 4. Shop level 2 -> 3 single-step confirms in 1 frame and advances age to 2
    d.update(Observation(3.5, True, "prep", 1, 2, {"炎": 4}))
    acts = d.update(Observation(4.0, True, "prep", 1, 3, {"炎": 4}))
    assert d.confirmed_shop_level == 3
    assert d.current_age == 2
    assert any(a.kind == "advance_age" and a.detail["from_age"] == 1 and a.detail["to_age"] == 2 for a in acts)

    # 5. Ready-wait phase (准备就绪消失) immediately switches to tens (2500) on 1 frame and locks civ
    acts = d.update(Observation(4.5, True, "ready_wait", 1, None, {"乌萨斯": 9}))
    assert d.confirmed_phase == "ready_wait"
    assert d.current_civ == "chinese"
    assert d.current_layer == "tens"
    assert d.current_intensity == 2500.0

    # 6. Battle phase confirms immediately on Frame 1 when enemy_count is visible, holds tens_comb (4100) for 5s, then scales by enemy total
    acts = d.update(Observation(5.0, True, "battle", 1, None, {"乌萨斯": 9}, enemy_count=18))
    assert d.confirmed_phase == "battle"
    assert d.current_civ == "chinese"
    assert d.current_layer == "tens_comb"
    assert d.current_intensity == 4100.0

    acts = d.update(Observation(10.5, True, "battle", 1, None, {"乌萨斯": 9}, enemy_count=18))
    assert d.current_intensity > 8000.0
    assert d.current_layer == "tens_comb_rare"

    # 7. Return to prep -> Exploration + intensity 0
    d.update(Observation(11.0, True, "prep", 2, 3, {"炎": 4}))
    acts = d.update(Observation(11.5, True, "prep", 2, 3, {"炎": 4}))
    assert d.confirmed_phase == "prep"
    assert d.current_layer == "exp"
    assert d.current_intensity == 0.0

    # 7b. Default Age 3 rule: Round 8 & Round 9 prep (Shop Lv.4) stay Age 2; Round 9 battle triggers Age 2 -> 3
    for r_num, t in ((4, 11.6), (6, 11.7), (8, 11.8), (9, 11.9)):
        d.update(Observation(t, True, "prep", r_num, 4, {"炎": 4}, ready_visible=True))
        d.update(Observation(t + 0.05, True, "prep", r_num, 4, {"炎": 4}, ready_visible=True))
    assert d.confirmed_round == 9 and d.current_age == 2
    acts_r9 = d.update(Observation(11.98, True, "battle", 9, None, None, enemy_count=12))
    assert [a.kind for a in acts_r9] == ["set_layer", "set_intensity", "advance_age"]
    assert acts_r9[2].detail["from_age"] == 2 and acts_r9[2].detail["to_age"] == 3
    assert d.current_age == 3

    # 8. Boss round 14 battle maxes combat (tens_comb_rare + 10000) while staying Age 3 (unless Shop 6)
    for t in (12.0, 12.5, 13.0):
        d.update(Observation(t, True, "battle", 14, None, None, enemy_count=0))
    assert d.confirmed_round == 14
    assert d.boss_active is True
    assert d.current_age == 3
    assert d.current_layer == "tens_comb_rare"
    assert d.current_intensity == 10000.0
    # Permanent HUD watermark (phase=None, source='maafw_hud') during battle must NOT drop to exp
    d.update(Observation(13.2, True, None, source="maafw_hud"))
    assert d.confirmed_phase == "battle"
    assert d.current_layer == "tens_comb_rare"

    # 8a. Round 15 Final Boss battle (Age 3, enemy_count visible) maxes combat THEN triggers Age 4 transition
    d.update(Observation(13.5, True, "prep", 15, 5, {"炎": 4}, ready_visible=True))
    d.update(Observation(14.0, True, "prep", 15, 5, {"炎": 4}, ready_visible=True))
    assert d.confirmed_round == 15 and d.current_age == 3
    acts_r15 = d.update(Observation(14.5, True, "battle", 15, None, None, enemy_count=55))
    kinds_r15 = [a.kind for a in acts_r15]
    assert kinds_r15 == ["set_layer", "set_intensity", "advance_age"], f"unexpected order: {kinds_r15}"
    assert acts_r15[0].detail["layer"] == "tens_comb_rare"
    assert acts_r15[1].detail["value"] == 10000.0
    assert acts_r15[2].detail["from_age"] == 3 and acts_r15[2].detail["to_age"] == 4
    assert d.current_age == 4

    # 8b. Out-of-match occlusion preserves state
    assert d.update(Observation(15.0, False)) == []
    assert d.confirmed_round == 15

    # 8c. Shop Lv.6 in prep triggers Age 4 early, so Round 15 Boss does NOT re-trigger advance_age
    d2 = StrongholdDirector(cfg)
    d2.update(Observation(1.0, True, "prep", 10, 5, {"炎": 4}, ready_visible=True))
    d2.update(Observation(1.5, True, "prep", 10, 5, {"炎": 4}, ready_visible=True))
    d2.update(Observation(2.0, True, "prep", 10, 6, {"炎": 4}, ready_visible=True))
    assert d2.current_age == 4
    d2.confirmed_round = 15
    acts_r15_early = d2.update(Observation(2.5, True, "battle", 15, None, None, enemy_count=40))
    assert all(a.kind != "advance_age" for a in acts_r15_early)

    # 8d. Random default civ & instant apply_mapping_change() mid-match
    cfg_rand = BridgeConfig(default_civ="random", phase_confirm_frames=1, faction_confirm_frames=1)
    dr = StrongholdDirector(cfg_rand)
    assert dr.current_civ in ("english", "chinese", "french", "hre", "mongols", "rus", "abbasid", "sultanate", "ottoman", "malian", "byzantine", "japanese", "jin", "scots", "viking")
    dr.update(Observation(1.0, True, "prep", 1, 1, {}, ready_visible=True))
    new_def = "japanese" if dr.current_civ != "japanese" else "byzantine"
    cfg_rand.default_civ = new_def
    acts_def = dr.apply_mapping_change()
    assert len(acts_def) == 1 and acts_def[0].kind == "start_civ" and acts_def[0].detail["civ"] == new_def
    dr.update(Observation(2.0, True, "prep", 1, 1, {"炎": 4}, ready_visible=True))
    assert dr.current_civ == "chinese"
    cfg_rand.faction_map["炎"] = "byzantine"
    acts_fac = dr.apply_mapping_change()
    assert len(acts_fac) == 1 and acts_fac[0].kind == "start_civ" and acts_fac[0].detail["civ"] == "byzantine"

    # 8e. Custom age_rules: Age 2 on_battle=True, Age 3 on_battle=False at Round 8, and 0=disabled
    cfg_cust = BridgeConfig(
        phase_confirm_frames=1,
        round_confirm_frames=1,
        new_match_confirm_frames=1,
        shop_level_confirm_frames=1,
        faction_confirm_frames=1,
    )
    cfg_cust.age_rules["2"] = {"round": 4, "on_battle": True, "shop_level": 0}
    cfg_cust.age_rules["3"] = {"round": 8, "on_battle": False, "shop_level": 5}
    dc = StrongholdDirector(cfg_cust)
    dc.update(Observation(1.0, True, "prep", 4, 3, {"炎": 4}, ready_visible=True))
    assert dc.current_age == 1  # shop_level=0 disabled & Round 4 is on_battle=True
    acts_c2 = dc.update(Observation(1.5, True, "battle", 4, None, None, enemy_count=6))
    assert any(a.kind == "advance_age" and a.detail["from_age"] == 1 and a.detail["to_age"] == 2 for a in acts_c2)
    dc.update(Observation(2.0, True, "prep", 6, 3, {"炎": 4}, ready_visible=True))
    dc.update(Observation(2.5, True, "prep", 8, 3, {"炎": 4}, ready_visible=True))
    assert dc.current_age == 3  # Round 8 on_battle=False triggers in prep

    # 9. Spectating / overlay (ready_visible=False) does NOT switch civ, and battle '7'->'1' OCR misread does NOT reset match
    d.confirmed_round = 7
    d.confirmed_phase = "battle"
    for k in range(5):
        d.update(Observation(12.0 + k * 0.3, True, "battle", 1, None, {"乌萨斯": 9}, enemy_count=5, ready_visible=False))
    assert d.confirmed_round == 7
    assert d.current_civ == "chinese"
    for k in range(3):
        d.update(Observation(14.0 + k * 0.3, True, "prep", 7, None, {"乌萨斯": 9}, ready_visible=False))
    assert d.current_civ == "chinese"
    print("PASS: state machine rules")


def test_real_ocr_screenshots():
    cfg = BridgeConfig(save_draw=True)
    rec = MaaStrongholdRecognizer(cfg)
    recorder = DebugDrawRecorder(cfg.max_debug_frames)
    base = Path(r"C:\Users\win11\screenbot_v2\config")
    cases = [
        (base / "_bench.png", True, "prep", 3, 1),
        (base / "debug_emu.png", True, "prep", 1, 1),
        (base / "debug_deploy.png", True, "prep", 4, None),
        (base / "debug_bg.png", False, None, None, None),
    ]
    for path, exp_match, exp_phase, exp_round, exp_shop in cases:
        if not path.is_file():
            continue
        img = cv2.imread(str(path), cv2.IMREAD_COLOR)
        report = rec.analyze_image(img, cfg)
        assert report is not None
        obs = report.observation
        assert obs.in_match == exp_match, (path.name, obs)
        assert obs.phase == exp_phase, (path.name, obs)
        if exp_round is not None:
            assert obs.round_num == exp_round, (path.name, obs)
        if exp_shop is not None:
            assert obs.shop_level == exp_shop, (path.name, obs)
        recorder.save(report)

    assert (SAVE_DRAW_DIR / "latest_draw.png").is_file()
    assert (SAVE_DRAW_DIR / "latest_raw.png").is_file()
    assert (SAVE_DRAW_DIR / "latest_meta.json").is_file()
    assert (SAVE_DRAW_DIR / "trace.jsonl").is_file()

    # Verify black-screen detection
    black = np.zeros((720, 1280, 3), dtype=np.uint8)
    b_rep = rec.analyze_image(black, cfg, method_label="BlackTest")
    assert b_rep is not None and b_rep.is_black_frame is True

    # Verify enemy counter parsing ('0/8' -> 8, '414' glitch -> 4, '105/1052' skull glitch -> 105, reject Chinese/letters)
    assert parse_enemy_text("0/8", "ocr_total_slash") == (8, 8)
    assert parse_enemy_text("0/4", "ocr_total_slash") == (4, 4)
    assert parse_enemy_text("414", "ocr_total_slash") == (4, 4)
    assert parse_enemy_text("104/105", "ocr_total_slash") == (105, 105)
    assert parse_enemy_text("105/1052", "ocr_total_slash") == (105, 105)
    assert parse_enemy_text("r0/97", "ocr_total_slash") == (97, 97)
    assert parse_enemy_text("r79/97", "ocr_total_slash") == (97, 97)
    assert parse_enemy_text("2/3选择策略", "ocr_total_slash") == (None, None)
    assert parse_enemy_text("3/3确定自选编队", "ocr_total_slash") == (None, None)
    assert parse_enemy_text("3", "ocr_total_slash") == (None, None)
    assert parse_enemy_text("12", "ocr_total_slash") == (None, None)
    assert parse_enemy_text("3/9", "ocr_total_slash") == (9, 9)

    # Verify pre-match strategy/squad select screenshots start exp music immediately
    for p_name in ("20261209_033527_042.png", "20261209_002156_774.png"):
        p_path = Path(r"C:\Users\win11\screenbot_v2\config\diag") / p_name
        if p_path.is_file():
            p_img = imread_unicode(p_path)
            p_rep = rec.analyze_image(p_img, cfg, method_label="PrematchTest")
            assert p_rep is not None and p_rep.observation.in_match is True and p_rep.observation.phase == "prep" and p_rep.observation.enemy_count is None, (p_name, p_rep.observation)

    # Verify 悬赏决策 overlay is recognized as in_match=True, phase='prep'
    bounty_raw = SAVE_DRAW_DIR / "20261214_061430_510_raw.png"
    if bounty_raw.is_file():
        b_img = imread_unicode(bounty_raw)
        b_rep = rec.analyze_image(b_img, cfg, method_label="BountyTest")
        assert b_rep is not None and b_rep.observation.in_match is True and b_rep.observation.phase == "prep", b_rep.observation

    # Verify Stronghold lobby is recognized as in_match=False, phase='lobby'
    lobby_raw = SAVE_DRAW_DIR / "20261214_060128_525_raw.png"
    if lobby_raw.is_file():
        l_img = imread_unicode(lobby_raw)
        l_rep = rec.analyze_image(l_img, cfg, method_label="LobbyTest")
        assert l_rep is not None and l_rep.observation.in_match is False and l_rep.observation.phase == "lobby", l_rep.observation

    print("PASS: MaaFramework OCR + save_draw + black-screen + enemy parsing")


def test_ingest_and_gui():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    q = queue.Queue()
    d = StrongholdDirector(BridgeConfig())
    srv = IngestServer(port, q, d.snapshot)
    assert srv.start()
    try:
        conn = HTTPConnection("127.0.0.1", port, timeout=2)
        conn.request("POST", "/observation", json.dumps({"in_match": True, "phase": "prep", "round": 2}), {"Content-Type": "application/json"})
        r1 = json.loads(conn.getresponse().read())
        assert r1["ok"] and not q.empty()
        conn.request("GET", "/status")
        r2 = json.loads(conn.getresponse().read())
        assert r2["ok"] and "state" in r2
        conn.close()
    finally:
        srv.stop()

    root = tk.Tk()
    root.attributes("-alpha", 0)
    app = StrongholdBridgeApp(root, dry_run=True)
    try:
        for i in range(4):
            app.select_tab(i)
            root.update()
        app._send_sim()
        app._refresh_age_rule_summaries()
        assert "3" in app.age_rule_vars
        time.sleep(0.2)
        root.update()
    finally:
        app.close()
    print("PASS: HTTP ingest & GUI 4-tab smoke test")


def test_live_aoe4_engine():
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", 8765)) == 0:
            print("SKIP: port 8765 already in use")
            return
    mgr = AoE4EngineManager("127.0.0.1", 8765)
    ok, msg = mgr.ensure_started()
    if not ok:
        print(f"SKIP: {msg}")
        return
    try:
        client = AoE4PlayerClient("127.0.0.1", 8765, dry_run=False)
        devs = client.get_devices()
        assert devs["ok"] and len(devs["devices"]) >= 2
        client._post_rtpc("mastervolume", 0.0)
        client.start_civ("rus", age=1, layer="exp", intensity=0.0)
        client.advance_age("rus", 1, 2)
        client.set_layer("rus", 2, 1, "tens_comb")
        client.set_intensity(6500.0)
        client.advance_age("rus", 2, 4, layer="tens_comb_rare", intensity=10000.0)
        client.stop()
        print("PASS: built-in AoE4EngineManager + Wwise engine integration")
    finally:
        mgr.stop()


if __name__ == "__main__":
    test_config_and_mapping()
    test_state_machine_rules()
    test_real_ocr_screenshots()
    test_ingest_and_gui()
    test_live_aoe4_engine()
