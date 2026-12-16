"""Standalone Stronghold Protocol <-> AoE4Music GUI with MaaFW save_draw debugger."""

from dataclasses import asdict
import json
import os
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import webbrowser

from .config import (
    AOE4_CIVS,
    APP_VERSION,
    BUNDLE_DIR,
    BridgeConfig,
    DEFAULT_AGE_RULES,
    DEFAULT_FACTION_MAP,
    FACTIONS,
    TELEMETRY_SERVER_URL,
    normalize_age_rules,
)
from .engine_manager import AoE4EngineManager, normalize_audio_dir
from .ingest_server import IngestServer
from .maa_engine import DEBUG_ROOT, DebugDrawRecorder, MaaStrongholdRecognizer, imread_unicode
from .ocr_adapter import WindowCapturer
from .player_client import AoE4PlayerClient
from .remote_audio import RemoteAudioPlayer, list_playback_devices
from .telemetry import TelemetryReporter, check_for_update
from .state_machine import (
    DirectorAction,
    Observation,
    StrongholdDirector,
    enemy_count_to_intensity,
)

BG = "#0e1824"
PANEL = "#162535"
BUTTON = "#24394b"
ACTIVE = "#3a566b"
GOLD = "#e6bd78"
TEXT = "#eef2f3"
MUTED = "#a7bdca"
GREEN = "#85d5bd"
WARN = "#ffa098"
FONT = "Microsoft YaHei UI"

LAYER_NAMES = {
    "exp": "采集探索 (Exploration)",
    "tens": "局势紧张 (Tension)",
    "tens_comb": "进入战斗 (Combat)",
    "tens_comb_rare": "激烈战斗 (Intense)",
}


def execute_actions(
    client: AoE4PlayerClient, actions: list[DirectorAction]
) -> list[str]:
    logs = []
    combat_sent = False
    for act in actions:
        d = act.detail
        if act.kind == "start_civ":
            client.start_civ(
                d["civ"],
                age=d["age"],
                layer=d["layer"],
                intensity=d["intensity"],
                playlist=d["playlist"],
            )
            logs.append(f"切换文明 → {AOE4_CIVS[d['civ']][0]} (时代 {d['age']})")
        elif act.kind == "advance_age":
            if combat_sent:
                time.sleep(0.06)
            client.advance_age(
                d["civ"],
                d["from_age"],
                d["to_age"],
                layer=d["layer"],
                intensity=d["intensity"],
                playlist=d["playlist"],
            )
            logs.append(f"时代演进 → 时代 {d['from_age']} → {d['to_age']}")
        elif act.kind == "set_layer":
            combat_sent = True
            res = client.set_layer(d["civ"], d["age"], d["playlist"], d["layer"])
            logs.append(f"音乐分层 → {LAYER_NAMES.get(res, res)}")
        elif act.kind == "set_intensity":
            combat_sent = True
            client.set_intensity(d["value"])
            logs.append(f"战斗强度 → {int(round(d['value']))}")
        elif act.kind == "stop":
            client.stop()
            logs.append("停止音乐")
    return logs


class RegionSnipOverlay:
    """Translucent fullscreen drag-snip mapped to game client 1280x720 coords."""

    def __init__(self, parent: tk.Tk, client_rect: tuple[int, int, int, int], on_done):
        self.client_rect = client_rect
        self.on_done = on_done
        self.top = tk.Toplevel(parent)
        self.top.attributes("-fullscreen", True)
        self.top.attributes("-topmost", True)
        self.top.attributes("-alpha", 0.35)
        self.top.configure(bg="#000000")
        self.canvas = tk.Canvas(self.top, bg="#000000", highlightthickness=0, cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)
        self.start = None
        self.rect_id = None
        self.canvas.bind("<ButtonPress-1>", self._down)
        self.canvas.bind("<B1-Motion>", self._move)
        self.canvas.bind("<ButtonRelease-1>", self._up)
        self.top.bind("<Escape>", lambda _e: self.top.destroy())

    def _down(self, e):
        self.start = (e.x_root, e.y_root)
        if self.rect_id:
            self.canvas.delete(self.rect_id)
        self.rect_id = self.canvas.create_rectangle(e.x, e.y, e.x, e.y, outline=GOLD, width=2)

    def _move(self, e):
        if not self.start or not self.rect_id:
            return
        sx, sy = self.start
        self.canvas.coords(self.rect_id, sx, sy, e.x_root, e.y_root)

    def _up(self, e):
        if not self.start:
            self.top.destroy()
            return
        x0, y0 = min(self.start[0], e.x_root), min(self.start[1], e.y_root)
        x1, y1 = max(self.start[0], e.x_root), max(self.start[1], e.y_root)
        self.top.destroy()
        if x1 - x0 < 6 or y1 - y0 < 6:
            return
        ox, oy, cw, ch = self.client_rect
        sx, sy = 1280.0 / max(1, cw), 720.0 / max(1, ch)
        rx = max(0, int(round((x0 - ox) * sx)))
        ry = max(0, int(round((y0 - oy) * sy)))
        rw = max(4, int(round((x1 - x0) * sx)))
        rh = max(4, int(round((y1 - y0) * sy)))
        self.on_done([rx, ry, rw, rh])


class StrongholdBridgeApp:
    def __init__(self, root: tk.Tk, dry_run: bool = False, start_engine: bool = True):
        self.r = root
        self.cfg = BridgeConfig.load()
        self.engine_mgr = AoE4EngineManager(self.cfg.player_host, self.cfg.player_port)
        self.client = AoE4PlayerClient(self.cfg.player_host, self.cfg.player_port, dry_run=dry_run)
        self.remote_player = RemoteAudioPlayer()
        self.remote_player.set_volume(self.cfg.volume)
        self.director = StrongholdDirector(self.cfg)
        self._director_lock = threading.Lock()
        self.capturer = WindowCapturer()
        self.recognizer = MaaStrongholdRecognizer(self.cfg)
        self.recorder = DebugDrawRecorder(self.cfg.max_debug_frames)

        self.obs_queue: queue.Queue = queue.Queue()
        self.ui_queue: queue.Queue = queue.Queue()
        self.running_bridge = False
        self.stop_event = threading.Event()
        self.ingest = IngestServer(self.cfg.ingest_port, self.obs_queue, self.director.snapshot)

        self._last_report = None
        self._last_save_draw_at = 0.0
        self._devices = [{"id": "default", "mode": "default", "device_id": 0, "is_default": True}]
        self._lan_url = ""

        self.r.title(f"帝国乐章 · 卫戍协议独立联动播放器 v{APP_VERSION} (MaaFramework)")
        self.r.configure(bg=BG)
        self.r.geometry("1100x800")
        self.r.minsize(980, 720)
        ico = BUNDLE_DIR / "companion.ico"
        if ico.is_file():
            self.r.iconbitmap(str(ico))

        self._style_ttk()
        self._build_header()
        self._build_tabs()
        self._build_tab_live()
        self._build_tab_mapping()
        self._build_tab_curve()
        self._build_tab_ocr()
        self.select_tab(0)

        if self.cfg.ingest_enabled:
            self.ingest.start()

        if start_engine and self.cfg.auto_start_engine and not dry_run:
            if self.cfg.engine_mode == "cloud":
                threading.Thread(target=self._boot_cloud, daemon=True).start()
            else:
                threading.Thread(target=self._boot_engine, daemon=True).start()

        self.telemetry = TelemetryReporter(
            self.cfg.cloud_server_url or TELEMETRY_SERVER_URL,
            self.cfg.client_id,
            APP_VERSION,
            self._telemetry_state,
        )
        if not dry_run:
            self.telemetry.start()
            threading.Thread(target=self._check_update_bg, daemon=True).start()

        self._worker = threading.Thread(target=self._loop, daemon=True)
        self._worker.start()
        self.r.after(120, self._poll_ui)
        self.r.protocol("WM_DELETE_WINDOW", self.close)

    def _boot_engine(self):
        ok, msg = self.engine_mgr.ensure_started(self.cfg.audio_dir, self.cfg.wrapper_exe)
        self.ui_queue.put(("log", msg))
        if not ok:
            self.ui_queue.put(("log", "提示：若未下载 assets，可点击上方「云端串流…」免下载直接听！"))
            return
        try:
            self.client.set_volume(self.cfg.volume)
            devs = self.client.get_devices()
            self.ui_queue.put(("devices", devs))
        except Exception as exc:
            self.ui_queue.put(("log", f"音频初始化提示: {exc}"))

    def _boot_cloud(self):
        url = self.cfg.cloud_server_url.strip()
        self.ui_queue.put(("log", f"正在连接云端串流服务器: {url} ..."))
        try:
            res = self.client.create_cloud_session(url)
            self.client.configure_cloud(url, res["session_id"], res.get("stream_url", ""))
            self.remote_player.set_volume(self.cfg.volume)
            self.remote_player.start(self.client.cloud_stream_url)
            devs = {"ok": True, "current": "default", "devices": list_playback_devices(), "lan": {"active": False, "url": ""}}
            self.ui_queue.put(("devices", devs))
            self.ui_queue.put(("health", (True, self.recognizer.find_window_hwnd(self.cfg.window_title) is not None)))
            self.ui_queue.put(("log", f"云端串流已连接 (192kbps MP3, 会话 {res['session_id'][:8]})"))
        except Exception as exc:
            self.ui_queue.put(("log", f"云端串流连接失败: {exc}"))

    def _style_ttk(self):
        st = ttk.Style(self.r)
        st.theme_use("clam")
        st.configure(
            "Dark.TCombobox",
            fieldbackground=BUTTON,
            background=BUTTON,
            foreground=TEXT,
            arrowcolor=GOLD,
            borderwidth=0,
            padding=4,
        )
        st.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", BUTTON)],
            foreground=[("readonly", TEXT)],
        )
        self.r.option_add("*TCombobox*Listbox*Background", PANEL)
        self.r.option_add("*TCombobox*Listbox*Foreground", TEXT)
        self.r.option_add("*TCombobox*Listbox*selectBackground", GOLD)
        self.r.option_add("*TCombobox*Listbox*selectForeground", BG)

    def _lbl(self, p, text="", size=12, color=TEXT, bold=False, **kw):
        return tk.Label(
            p,
            text=text,
            bg=p["bg"],
            fg=color,
            font=(FONT, -size, "bold" if bold else "normal"),
            anchor="w",
            **kw,
        )

    def _btn(self, p, text, cmd, size=12, primary=False):
        return tk.Button(
            p,
            text=text,
            command=cmd,
            font=(FONT, -size, "bold" if primary else "normal"),
            bg=GOLD if primary else BUTTON,
            fg=BG if primary else TEXT,
            activebackground=ACTIVE,
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            padx=10,
            pady=5,
            cursor="hand2",
            highlightthickness=0,
        )

    def _build_header(self):
        top = tk.Frame(self.r, bg=BG)
        top.pack(fill="x", padx=20, pady=(12, 8))
        self._lbl(top, "♜  卫戍协议 · 帝国乐章 (MaaFW)", 20, GOLD, True).pack(side="left")
        tab_bar = tk.Frame(top, bg=BG)
        tab_bar.pack(side="right")
        self.tab_btns = []
        self.tab_frames = []
        for idx, name in enumerate(["实时联动", "阵营与时代", "曲线与防抖", "MaaFW与Debug"]):
            b = self._btn(tab_bar, name, lambda i=idx: self.select_tab(i), 12)
            b.pack(side="left", padx=(6, 0))
            self.tab_btns.append(b)

    def _check_update_bg(self):
        info = check_for_update(self.cfg.cloud_server_url or TELEMETRY_SERVER_URL, APP_VERSION)
        if info:
            self.ui_queue.put(("update_available", info))

    def _telemetry_state(self) -> tuple[str, bool, str, int]:
        mode = "cloud" if self.client.cloud_mode else "local"
        return (mode, bool(self.director.music_started), self.director.current_civ, int(self.director.current_age))

    def _build_tabs(self):
        self.update_bar = tk.Frame(self.r, bg="#2c2416", highlightbackground=GOLD, highlightthickness=1, padx=14, pady=6)
        self.update_lbl = tk.Label(
            self.update_bar,
            text="",
            bg="#2c2416",
            fg=GOLD,
            font=(FONT, -12, "bold"),
            cursor="hand2",
            anchor="w",
        )
        self.update_lbl.pack(side="left", fill="x", expand=True)
        self._update_url = "https://github.com/yulisukida/StrongholdOpus/releases/latest"
        self.update_lbl.bind("<Button-1>", lambda _e: webbrowser.open(self._update_url))
        tk.Button(
            self.update_bar,
            text="×",
            command=self.update_bar.pack_forget,
            bg="#2c2416",
            fg=MUTED,
            activebackground="#2c2416",
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            font=(FONT, -13, "bold"),
            cursor="hand2",
        ).pack(side="right")

        self.body = tk.Frame(self.r, bg=BG)
        self.body.pack(fill="both", expand=True, padx=20, pady=(0, 14))
        for _ in range(4):
            f = tk.Frame(self.body, bg=BG)
            self.tab_frames.append(f)

    def select_tab(self, idx: int):
        for i, f in enumerate(self.tab_frames):
            f.pack_forget()
            b = self.tab_btns[i]
            if i == idx:
                b.configure(bg=GOLD, fg=BG, activebackground=GOLD, activeforeground=BG)
            else:
                b.configure(bg=BUTTON, fg=TEXT, activebackground=ACTIVE, activeforeground=TEXT)
        self.tab_frames[idx].pack(fill="both", expand=True)
        if idx == 2:
            self.redraw_curve()

    def _build_tab_live(self):
        p = self.tab_frames[0]
        bar = tk.Frame(p, bg=PANEL, padx=14, pady=10)
        bar.pack(fill="x", pady=(0, 8))

        self.badge_player = self._lbl(bar, "引擎: 启动中", 12, MUTED)
        self.badge_player.pack(side="left", padx=(0, 14))
        self.badge_win = self._lbl(bar, "窗口: 检测中", 12, MUTED)
        self.badge_win.pack(side="left", padx=(0, 14))
        self.badge_luma = self._lbl(bar, "画面: --", 12, MUTED)
        self.badge_luma.pack(side="left")

        self.save_draw_var = tk.BooleanVar(value=self.cfg.save_draw)
        tk.Checkbutton(
            bar,
            text="save_draw 落盘",
            variable=self.save_draw_var,
            command=self._toggle_save_draw,
            bg=PANEL,
            fg=GOLD,
            selectcolor=BUTTON,
            activebackground=PANEL,
            activeforeground=GOLD,
            font=(FONT, -12, "bold"),
        ).pack(side="right", padx=(8, 0))
        self._btn(bar, "📂 调试目录", self._open_debug_dir, 11).pack(side="right", padx=3)
        self._btn(bar, "📸 固定帧", self._pin_frame, 11).pack(side="right", padx=3)
        self._btn(bar, "停止音乐", self._stop_music, 11).pack(side="right", padx=3)
        self._btn(bar, "重置本局", self._reset_match, 11).pack(side="right", padx=3)
        self.toggle_btn = self._btn(bar, "▶ 开始联动", self._toggle_bridge, 12, primary=True)
        self.toggle_btn.pack(side="right", padx=4)

        # Built-in AoE4 audio strip
        audio = tk.Frame(p, bg=PANEL, padx=14, pady=8)
        audio.pack(fill="x", pady=(0, 8))
        self._lbl(audio, "音量", 11, MUTED).pack(side="left")
        self.vol_var = tk.IntVar(value=self.cfg.volume)
        self.vol_lbl = self._lbl(audio, f"{self.cfg.volume}%", 11, GOLD, True, width=5)
        self.vol_lbl.pack(side="left", padx=(4, 2))
        tk.Scale(
            audio,
            from_=0,
            to=150,
            orient="horizontal",
            variable=self.vol_var,
            command=self._on_volume,
            showvalue=False,
            bg=PANEL,
            fg=GOLD,
            troughcolor=BUTTON,
            highlightthickness=0,
            length=130,
        ).pack(side="left", padx=(0, 12))

        self._lbl(audio, "输出设备", 11, MUTED).pack(side="left")
        self.out_var = tk.StringVar(value="系统默认设备")
        self.out_combo = ttk.Combobox(
            audio, textvariable=self.out_var, state="readonly", width=24, style="Dark.TCombobox"
        )
        self.out_combo.pack(side="left", padx=6)
        self.out_combo.bind("<<ComboboxSelected>>", lambda *_: self._select_output())
        self.lan_lbl = self._lbl(audio, "", 11, GREEN)
        self.lan_lbl.pack(side="left", padx=(6, 0))
        self._btn(audio, "选择 assets…", self._choose_audio_dir, 11).pack(side="right")
        self._btn(audio, "☁ 云端串流…", self._open_cloud_dialog, 11).pack(side="right", padx=(0, 6))

        cards = tk.Frame(p, bg=BG)
        cards.pack(fill="x", pady=(0, 8))
        for c in range(3):
            cards.columnconfigure(c, weight=1, uniform="c")

        self.card_vars = {}
        specs = [
            ("phase", "当前阶段", "未在对局"),
            ("round", "回合 / 商店等级", "回合 1  ·  商店 1 级"),
            ("civ", "当前文明", "英格兰 (English)"),
            ("age", "当前时代", "Ⅰ 黑暗时代"),
            ("layer", "音乐分层", LAYER_NAMES["exp"]),
            ("enemy", "怪物数量 (平滑)", "0.0"),
        ]
        for idx, (k, title, init) in enumerate(specs):
            box = tk.Frame(cards, bg=PANEL, padx=12, pady=8)
            box.grid(row=idx // 3, column=idx % 3, sticky="nsew", padx=4, pady=3)
            self._lbl(box, title, 11, MUTED).pack(fill="x")
            lbl = self._lbl(box, init, 14, GOLD if k in ("civ", "age") else TEXT, True)
            lbl.pack(fill="x", pady=(3, 0))
            self.card_vars[k] = lbl

        int_box = tk.Frame(p, bg=PANEL, padx=14, pady=8)
        int_box.pack(fill="x", pady=(0, 8))
        hdr = tk.Frame(int_box, bg=PANEL)
        hdr.pack(fill="x")
        self._lbl(hdr, "战斗强度 (0 ~ 10000)", 11, MUTED).pack(side="left")
        self.int_val_lbl = self._lbl(hdr, "0", 12, GOLD, True)
        self.int_val_lbl.pack(side="right")
        self.int_bar = ttk.Progressbar(int_box, maximum=10000, mode="determinate")
        self.int_bar.pack(fill="x", pady=(4, 0))

        # Built-in Live Simulator
        sim = tk.Frame(p, bg=PANEL, padx=14, pady=8)
        sim.pack(fill="x", pady=(0, 8))
        self._lbl(sim, "实时模拟器（无需开游戏即可测试联动规则）", 11, GOLD, True).pack(fill="x", pady=(0, 4))
        row1 = tk.Frame(sim, bg=PANEL)
        row1.pack(fill="x")
        self.sim_phase = tk.StringVar(value="prep")
        ttk.Combobox(row1, textvariable=self.sim_phase, values=["prep", "ready_wait", "battle"], state="readonly", width=10, style="Dark.TCombobox").pack(side="left", padx=(0, 8))
        self._lbl(row1, "回合", 11, MUTED).pack(side="left")
        self.sim_round = tk.IntVar(value=1)
        tk.Spinbox(row1, from_=1, to=15, textvariable=self.sim_round, width=4, bg=BUTTON, fg=TEXT, bd=0).pack(side="left", padx=(4, 10))
        self._lbl(row1, "商店", 11, MUTED).pack(side="left")
        self.sim_shop = tk.IntVar(value=1)
        tk.Spinbox(row1, from_=1, to=6, textvariable=self.sim_shop, width=4, bg=BUTTON, fg=TEXT, bd=0).pack(side="left", padx=(4, 10))
        self._lbl(row1, "怪物数", 11, MUTED).pack(side="left")
        self.sim_enemy = tk.IntVar(value=0)
        tk.Scale(row1, from_=0, to=25, orient="horizontal", variable=self.sim_enemy, bg=PANEL, fg=GOLD, troughcolor=BUTTON, highlightthickness=0, length=140).pack(side="left", padx=(4, 10))
        self._btn(row1, "发送模拟帧", self._send_sim, 11, primary=True).pack(side="right")

        row2 = tk.Frame(sim, bg=PANEL)
        row2.pack(fill="x", pady=(4, 0))
        self._lbl(row2, "阵营A", 11, MUTED).pack(side="left")
        self.sim_f1 = tk.StringVar(value="炎")
        ttk.Combobox(row2, textvariable=self.sim_f1, values=FACTIONS, state="readonly", width=9, style="Dark.TCombobox").pack(side="left", padx=4)
        self.sim_c1 = tk.IntVar(value=4)
        tk.Spinbox(row2, from_=0, to=12, textvariable=self.sim_c1, width=4, bg=BUTTON, fg=TEXT, bd=0).pack(side="left", padx=(0, 12))
        self._lbl(row2, "阵营B", 11, MUTED).pack(side="left")
        self.sim_f2 = tk.StringVar(value="乌萨斯")
        ttk.Combobox(row2, textvariable=self.sim_f2, values=FACTIONS, state="readonly", width=9, style="Dark.TCombobox").pack(side="left", padx=4)
        self.sim_c2 = tk.IntVar(value=2)
        tk.Spinbox(row2, from_=0, to=12, textvariable=self.sim_c2, width=4, bg=BUTTON, fg=TEXT, bd=0).pack(side="left")

        log_box = tk.Frame(p, bg=PANEL, padx=10, pady=6)
        log_box.pack(fill="both", expand=True)
        self.log_text = tk.Text(log_box, bg=BG, fg=TEXT, font=(FONT, -11), bd=0, height=7, state="disabled")
        self.log_text.pack(fill="both", expand=True)

    def _build_tab_mapping(self):
        p = self.tab_frames[1]
        box = tk.Frame(p, bg=PANEL, padx=16, pady=12)
        box.pack(fill="x", pady=(0, 10))
        self._lbl(box, "10 大阵营 → 帝国时代 IV 文明映射（仅在准备阶段生效，打平保持当前文明）", 13, GOLD, True).pack(fill="x", pady=(0, 8))

        grid = tk.Frame(box, bg=PANEL)
        grid.pack(fill="x")
        for c in range(2):
            grid.columnconfigure(c, weight=1, uniform="m")

        civ_labels = [f"{v[0]} ({v[1]})" for v in AOE4_CIVS.values()]
        self._civ_label_to_key = {f"{v[0]} ({v[1]})": k for k, v in AOE4_CIVS.items()}
        self._civ_key_to_label = {k: f"{v[0]} ({v[1]})" for k, v in AOE4_CIVS.items()}

        self.map_vars: dict[str, tk.StringVar] = {}
        for idx, faction in enumerate(FACTIONS):
            row = tk.Frame(grid, bg=PANEL, pady=4)
            row.grid(row=idx % 5, column=idx // 5, sticky="ew", padx=12)
            self._lbl(row, faction, 12, TEXT, True, width=10).pack(side="left")
            var = tk.StringVar(value=self._civ_key_to_label[self.cfg.faction_map[faction]])
            cb = ttk.Combobox(row, textvariable=var, values=civ_labels, state="readonly", style="Dark.TCombobox")
            cb.pack(side="left", fill="x", expand=True)
            self.map_vars[faction] = var

        foot = tk.Frame(box, bg=PANEL)
        foot.pack(fill="x", pady=(10, 0))
        self._lbl(foot, "默认初始文明", 12, MUTED).pack(side="left", padx=(0, 8))
        def_civ_labels = ["随机 (Random)"] + civ_labels
        self._def_label_to_key = {"随机 (Random)": "random", **self._civ_label_to_key}
        self._def_key_to_label = {"random": "随机 (Random)", **self._civ_key_to_label}
        self.def_civ_var = tk.StringVar(
            value=self._def_key_to_label.get(self.cfg.default_civ, self._civ_key_to_label["english"])
        )
        ttk.Combobox(foot, textvariable=self.def_civ_var, values=def_civ_labels, state="readonly", style="Dark.TCombobox", width=24).pack(side="left")
        self._btn(foot, "保存并生效", self._save_mapping, 11, primary=True).pack(side="right", padx=(8, 0))
        self._btn(foot, "恢复默认映射", self._reset_mapping, 11).pack(side="right")

        age_box = tk.Frame(p, bg=PANEL, padx=16, pady=12)
        age_box.pack(fill="both", expand=True)
        self._lbl(age_box, "时代演进规则（回合 / 战斗上本 / 商店等级自定义，单局只升不降）", 13, GOLD, True).pack(fill="x", pady=(0, 8))

        age_grid = tk.Frame(age_box, bg=PANEL)
        age_grid.pack(fill="x")
        age_grid.columnconfigure(0, weight=2)
        age_grid.columnconfigure(1, weight=1)
        age_grid.columnconfigure(2, weight=2)
        age_grid.columnconfigure(3, weight=1)
        age_grid.columnconfigure(4, weight=3)

        headers = ["时代", "触发回合 (0=禁用)", "战斗上本（进战触发升级音乐）", "触发商店等级 (0=禁用)", "当前生效规则"]
        for col_idx, h_txt in enumerate(headers):
            self._lbl(age_grid, h_txt, 11, MUTED, True).grid(row=0, column=col_idx, sticky="w", padx=6, pady=(0, 6))

        fixed_cells = ["Ⅰ 黑暗时代 (Age 1)", "第 1 回合起步", "—", "商店 1 级起步", "开局初始时代"]
        for col_idx, c_txt in enumerate(fixed_cells):
            self._lbl(age_grid, c_txt, 12, MUTED if col_idx > 0 else TEXT).grid(row=1, column=col_idx, sticky="w", padx=6, pady=4)

        self.age_rule_vars: dict[str, tuple[tk.StringVar, tk.BooleanVar, tk.StringVar, tk.Label]] = {}
        age_titles = {
            "2": "Ⅱ 封建时代 (Age 2)",
            "3": "Ⅲ 城堡时代 (Age 3)",
            "4": "Ⅳ 帝王时代 (Age 4)",
        }
        rules = normalize_age_rules(self.cfg.age_rules)
        for row_idx, age_key in enumerate(("2", "3", "4"), start=2):
            rule = rules[age_key]
            self._lbl(age_grid, age_titles[age_key], 12, TEXT, True).grid(row=row_idx, column=0, sticky="w", padx=6, pady=5)

            r_var = tk.StringVar(value=str(rule["round"]))
            tk.Spinbox(
                age_grid, from_=0, to=15, textvariable=r_var, width=5,
                bg=BUTTON, fg=TEXT, insertbackground=GOLD, bd=0, font=(FONT, -12),
            ).grid(row=row_idx, column=1, sticky="w", padx=6, pady=5)

            b_var = tk.BooleanVar(value=bool(rule["on_battle"]))
            tk.Checkbutton(
                age_grid, text="进入战斗时上本", variable=b_var,
                command=self._refresh_age_rule_summaries,
                bg=PANEL, fg=TEXT, selectcolor=BUTTON, activebackground=PANEL, activeforeground=GOLD,
                font=(FONT, -11),
            ).grid(row=row_idx, column=2, sticky="w", padx=6, pady=5)

            s_var = tk.StringVar(value=str(rule["shop_level"]))
            tk.Spinbox(
                age_grid, from_=0, to=6, textvariable=s_var, width=5,
                bg=BUTTON, fg=TEXT, insertbackground=GOLD, bd=0, font=(FONT, -12),
            ).grid(row=row_idx, column=3, sticky="w", padx=6, pady=5)

            sum_lbl = self._lbl(age_grid, "", 11, GREEN)
            sum_lbl.grid(row=row_idx, column=4, sticky="w", padx=6, pady=5)

            r_var.trace_add("write", lambda *_: self._refresh_age_rule_summaries())
            s_var.trace_add("write", lambda *_: self._refresh_age_rule_summaries())
            self.age_rule_vars[age_key] = (r_var, b_var, s_var, sum_lbl)

        self._refresh_age_rule_summaries()

        age_foot = tk.Frame(age_box, bg=PANEL)
        age_foot.pack(fill="x", pady=(12, 0))
        self._lbl(
            age_foot,
            "勾选“进入战斗时上本”后，到达该回合时等进入作战（敌人计数出现）触发战斗升级音乐；若提前升到对应商店等级则直接升级。",
            11,
            MUTED,
        ).pack(side="left", fill="x", expand=True)
        self._btn(age_foot, "保存时代规则", self._save_age_rules, 11, primary=True).pack(side="right", padx=(8, 0))
        self._btn(age_foot, "恢复默认时代规则", self._reset_age_rules, 11).pack(side="right")

    def _build_tab_curve(self):
        p = self.tab_frames[2]
        top = tk.Frame(p, bg=PANEL, padx=14, pady=12)
        top.pack(fill="x", pady=(0, 10))
        self._lbl(top, "怪物数量 → 战斗强度曲线预览", 13, GOLD, True).pack(fill="x", pady=(0, 6))
        self.curve_canvas = tk.Canvas(top, bg=BG, height=220, highlightthickness=0)
        self.curve_canvas.pack(fill="x")

        form = tk.Frame(p, bg=PANEL, padx=14, pady=12)
        form.pack(fill="both", expand=True)
        for c in range(4):
            form.columnconfigure(c, weight=1)

        self.curve_vars: dict[str, tk.StringVar] = {}
        fields = [
            ("enemy_max_for_full_intensity", "满强度怪物数"),
            ("curve_gamma", "曲线指数 (gamma)"),
            ("min_combat_intensity", "战斗基础强度"),
            ("tens_threshold", "紧张层阈值"),
            ("comb_threshold", "战斗层阈值"),
            ("rare_threshold", "激烈战斗阈值"),
            ("layer_hysteresis", "降层迟滞 (防抖)"),
            ("enemy_ema_alpha", "怪物数平滑 (EMA)"),
            ("battle_end_grace_sec", "战后缓降 (秒)"),
            ("layer_cooldown_sec", "降层冷却 (秒)"),
            ("poll_interval_ms", "轮询间隔 (ms)"),
            ("phase_confirm_frames", "阶段确认帧数"),
        ]
        for idx, (key, label_txt) in enumerate(fields):
            cell = tk.Frame(form, bg=PANEL, pady=4)
            cell.grid(row=idx // 4, column=idx % 4, sticky="ew", padx=8)
            self._lbl(cell, label_txt, 11, MUTED).pack(fill="x")
            var = tk.StringVar(value=str(getattr(self.cfg, key)))
            var.trace_add("write", lambda *_: self.redraw_curve())
            tk.Entry(cell, textvariable=var, bg=BUTTON, fg=TEXT, insertbackground=GOLD, bd=0, font=(FONT, -12)).pack(fill="x", ipady=4, pady=(2, 0))
            self.curve_vars[key] = var

        self._btn(form, "保存曲线与防抖参数", self._save_curve, 12, primary=True).grid(
            row=4, column=3, sticky="e", padx=8, pady=(12, 0)
        )

    def _build_tab_ocr(self):
        p = self.tab_frames[3]
        top = tk.Frame(p, bg=PANEL, padx=14, pady=10)
        top.pack(fill="x", pady=(0, 8))
        self._lbl(top, "窗口标题", 11, MUTED).pack(side="left")
        self.win_title_var = tk.StringVar(value=self.cfg.window_title)
        tk.Entry(top, textvariable=self.win_title_var, bg=BUTTON, fg=TEXT, bd=0, width=12, font=(FONT, -12)).pack(side="left", padx=(4, 10), ipady=3)
        self._lbl(top, "截图方式", 11, MUTED).pack(side="left")
        self.sc_method_var = tk.StringVar(value=self.cfg.screencap_method)
        ttk.Combobox(top, textvariable=self.sc_method_var, values=["FramePool", "DXGI_DesktopDup", "GDI", "PrintWindow"], state="readonly", width=15, style="Dark.TCombobox").pack(side="left", padx=(4, 10))
        self._lbl(top, "怪物识别", 11, MUTED).pack(side="left")
        self.enemy_mode_var = tk.StringVar(value=self.cfg.enemy_mode)
        ttk.Combobox(top, textvariable=self.enemy_mode_var, values=["ocr_total_slash", "ocr_remaining_slash", "ocr_number", "red_hp_bars"], state="readonly", width=18, style="Dark.TCombobox").pack(side="left", padx=4)

        self._btn(top, "从图片测试", self._test_image_file, 11).pack(side="right", padx=3)
        self._btn(top, "抓取一帧并保存 save_draw", self._test_live_grab, 11, primary=True).pack(side="right", padx=3)

        reg_box = tk.Frame(p, bg=PANEL, padx=14, pady=8)
        reg_box.pack(fill="x", pady=(0, 8))
        self.reg_vars: dict[str, tk.StringVar] = {}
        for rname, rect in self.cfg.regions.items():
            row = tk.Frame(reg_box, bg=PANEL, pady=2)
            row.pack(fill="x")
            self._lbl(row, rname, 12, GOLD, True, width=14).pack(side="left")
            var = tk.StringVar(value=json.dumps(rect))
            tk.Entry(row, textvariable=var, bg=BUTTON, fg=TEXT, bd=0, font=(FONT, -12)).pack(side="left", fill="x", expand=True, ipady=3, padx=(0, 8))
            self._btn(row, "框选", lambda k=rname: self._snip_region(k), 11).pack(side="right")
            self.reg_vars[rname] = var

        foot = tk.Frame(p, bg=PANEL, padx=14, pady=8)
        foot.pack(fill="both", expand=True)
        self._btn(foot, "保存 MaaFW 识别配置", self._save_ocr, 12, primary=True).pack(anchor="e", pady=(0, 6))
        self.ocr_out = tk.Text(foot, bg=BG, fg=GREEN, font=(FONT, -11), bd=0, height=8, state="disabled")
        self.ocr_out.pack(fill="both", expand=True)

    def redraw_curve(self):
        c = getattr(self, "curve_canvas", None)
        if not c:
            return
        c.delete("all")
        w = max(400, c.winfo_width())
        h = max(180, c.winfo_height())
        pad_l, pad_r, pad_t, pad_b = 44, 18, 14, 24
        pw, ph = w - pad_l - pad_r, h - pad_t - pad_b
        tmp = BridgeConfig.load()
        try:
            tmp.enemy_max_for_full_intensity = int(float(self.curve_vars["enemy_max_for_full_intensity"].get()))
            tmp.curve_gamma = float(self.curve_vars["curve_gamma"].get())
            tmp.min_combat_intensity = int(float(self.curve_vars["min_combat_intensity"].get()))
            tmp.tens_threshold = int(float(self.curve_vars["tens_threshold"].get()))
            tmp.comb_threshold = int(float(self.curve_vars["comb_threshold"].get()))
            tmp.rare_threshold = int(float(self.curve_vars["rare_threshold"].get()))
        except Exception:
            pass

        for thresh, col, name in (
            (tmp.tens_threshold, "#5fa8d3", "紧张"),
            (tmp.comb_threshold, "#e6bd78", "战斗"),
            (tmp.rare_threshold, "#e07a5f", "激烈"),
        ):
            y = pad_t + ph * (1.0 - max(0.0, min(10000.0, thresh)) / 10000.0)
            c.create_line(pad_l, y, w - pad_r, y, fill=col, dash=(4, 4))
            c.create_text(pad_l + 6, y - 8, text=f"{name} {thresh}", fill=col, anchor="w", font=(FONT, -10))

        pts = []
        max_x = max(15, tmp.enemy_max_for_full_intensity + 5)
        for i in range(max_x + 1):
            x = pad_l + pw * (i / max_x)
            val = enemy_count_to_intensity(i, tmp)
            y = pad_t + ph * (1.0 - val / 10000.0)
            pts.extend([x, y])
        if len(pts) >= 4:
            c.create_line(*pts, fill=GREEN, width=2)
        c.create_text(pad_l, h - 10, text="0 怪", fill=MUTED, anchor="w", font=(FONT, -10))
        c.create_text(w - pad_r, h - 10, text=f"{max_x} 怪", fill=MUTED, anchor="e", font=(FONT, -10))

    def _log(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{ts}] {msg}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _toggle_save_draw(self):
        self.cfg.save_draw = bool(self.save_draw_var.get())
        self.cfg.save()
        self.recognizer.sync_config(self.cfg)
        self._log(f"save_draw 调试落盘 → {'开启' if self.cfg.save_draw else '关闭'}")

    def _open_debug_dir(self):
        DEBUG_ROOT.mkdir(parents=True, exist_ok=True)
        os.startfile(str(DEBUG_ROOT))

    def _pin_frame(self):
        if self._last_report is None:
            self._log("暂无可固定的识别帧")
            return
        paths = self.recorder.save(self._last_report, self.director.snapshot(), pin=True)
        self._log(f"已固定保存当前帧 → {paths['draw']}")

    def _on_volume(self, val):
        v = int(float(val))
        self.vol_lbl.configure(text=f"{v}%")
        self.cfg.volume = v
        if self.client.cloud_mode:
            self.remote_player.set_volume(v)
            return
        try:
            self.client.set_volume(v)
        except Exception:
            pass

    def _select_output(self):
        idx = self.out_combo.current()
        if 0 <= idx < len(self._devices):
            d = self._devices[idx]
            if self.client.cloud_mode:
                self.remote_player.set_device(d.get("device_id"))
                return
            try:
                res = self.client.set_output(d["mode"], d.get("device_id", 0))
                lan = res.get("lan", {})
                self._lan_url = lan.get("url", "") if lan.get("active") else ""
                self.lan_lbl.configure(text=self._lan_url)
            except Exception as exc:
                self._log(f"切换输出设备失败: {exc}")

    def _open_cloud_dialog(self):
        dlg = tk.Toplevel(self.r)
        dlg.title("云端串流 / 引擎模式设置")
        dlg.configure(bg=BG)
        dlg.geometry("500x260")
        dlg.transient(self.r)
        dlg.grab_set()

        box = tk.Frame(dlg, bg=PANEL, padx=16, pady=14)
        box.pack(fill="both", expand=True, padx=14, pady=14)
        self._lbl(box, "选择音频引擎来源（云端模式无需下载 1.5GB assets）", 13, GOLD, True).pack(fill="x", pady=(0, 10))

        mode_var = tk.StringVar(value=self.cfg.engine_mode)
        rb_row = tk.Frame(box, bg=PANEL)
        rb_row.pack(fill="x", pady=(0, 8))
        for val, txt in [("local", "本地引擎 (assets)"), ("cloud", "云端串流服务器 (192kbps MP3)")]:
            tk.Radiobutton(
                rb_row, text=txt, variable=mode_var, value=val,
                bg=PANEL, fg=TEXT, selectcolor=BUTTON, activebackground=PANEL, activeforeground=GOLD,
                font=(FONT, -12),
            ).pack(side="left", padx=(0, 14))

        url_row = tk.Frame(box, bg=PANEL)
        url_row.pack(fill="x", pady=(4, 8))
        self._lbl(url_row, "服务器地址:", 12, MUTED).pack(side="left", padx=(0, 8))
        url_var = tk.StringVar(value=self.cfg.cloud_server_url)
        tk.Entry(url_row, textvariable=url_var, bg=BUTTON, fg=TEXT, insertbackground=GOLD, bd=0, font=(FONT, -12)).pack(side="left", fill="x", expand=True, ipady=4)

        status_lbl = self._lbl(box, "", 11, GREEN)
        status_lbl.pack(fill="x", pady=(2, 10))

        def _test():
            try:
                h = self.client.cloud_health(url_var.get())
                status_lbl.configure(text=f"在线正常 · 会话 {h.get('active_sessions', 0)}/{h.get('max_sessions', 4)} · {h.get('codec', '')}", fg=GREEN)
            except Exception as exc:
                status_lbl.configure(text=f"连接失败: {exc}", fg=WARN)

        def _apply():
            self.cfg.engine_mode = mode_var.get()
            self.cfg.cloud_server_url = url_var.get().strip() or "http://35.220.132.245:8780"
            self.cfg.save()
            dlg.destroy()
            self.remote_player.stop()
            self.client.close_cloud_session()
            if self.cfg.engine_mode == "cloud":
                self.engine_mgr.stop()
                threading.Thread(target=self._boot_cloud, daemon=True).start()
            else:
                self.client.configure_local(self.cfg.player_host, self.cfg.player_port)
                threading.Thread(target=self._boot_engine, daemon=True).start()

        btns = tk.Frame(box, bg=PANEL)
        btns.pack(fill="x")
        self._btn(btns, "测试服务器", _test, 11).pack(side="left")
        self._btn(btns, "取消", dlg.destroy, 11).pack(side="right", padx=(6, 0))
        self._btn(btns, "保存并连接", _apply, 11, primary=True).pack(side="right")

    def _choose_audio_dir(self):
        chosen = filedialog.askdirectory(parent=self.r, title="选择《帝国时代 IV》或 assets 目录")
        if not chosen:
            return
        resolved = normalize_audio_dir(chosen)
        if not resolved:
            messagebox.showwarning("目录无效", "未找到 audio/Media 与 audiohigh/Media", parent=self.r)
            return
        self.cfg.audio_dir = str(resolved)
        self.cfg.save()
        ok, msg = self.engine_mgr.reload_audio_dir(resolved)
        self._log(msg)

    def _toggle_bridge(self):
        self.running_bridge = not self.running_bridge
        self.toggle_btn.configure(text="⏸ 暂停联动" if self.running_bridge else "▶ 开始联动")
        self._log("联动已开启" if self.running_bridge else "联动已暂停")

    def _reset_match(self):
        with self._director_lock:
            acts = self.director.reset_match(stop_music=True)
        self.ui_queue.put(("actions", acts))
        self._log("已重置本局状态")

    def _stop_music(self):
        try:
            self.client.stop()
            self._log("已发送停止音乐指令")
        except Exception as exc:
            self._log(f"停止音乐失败: {exc}")

    def _send_sim(self):
        f1, c1 = self.sim_f1.get(), int(self.sim_c1.get())
        f2, c2 = self.sim_f2.get(), int(self.sim_c2.get())
        factions = {}
        if c1 > 0:
            factions[f1] = c1
        if c2 > 0 and f2 != f1:
            factions[f2] = c2
        obs = Observation(
            timestamp=time.monotonic(),
            in_match=True,
            phase=self.sim_phase.get(),
            round_num=int(self.sim_round.get()),
            shop_level=int(self.sim_shop.get()),
            factions=factions,
            enemy_count=int(self.sim_enemy.get()),
            source="sim",
        )
        for _ in range(max(1, self.cfg.phase_confirm_frames)):
            self.obs_queue.put(obs)

    def _save_mapping(self):
        for f, var in self.map_vars.items():
            self.cfg.faction_map[f] = self._civ_label_to_key[var.get()]
        self.cfg.default_civ = self._def_label_to_key.get(self.def_civ_var.get(), "english")
        self.cfg.save()
        with self._director_lock:
            acts = self.director.apply_mapping_change()
            snap = self.director.snapshot()
        self.ui_queue.put(("snap", snap))
        if acts:
            self._log("阵营映射已保存，立即切换当前配乐")
            threading.Thread(target=self._run_actions_async, args=(acts,), daemon=True).start()
        else:
            self._log("阵营映射已保存并生效")

    def _run_actions_async(self, acts: list[DirectorAction]):
        try:
            for line in execute_actions(self.client, acts):
                self.ui_queue.put(("log", line))
        except Exception as exc:
            self.ui_queue.put(("log", f"立即切歌失败: {exc}"))

    def _reset_mapping(self):
        for f, var in self.map_vars.items():
            var.set(self._civ_key_to_label[DEFAULT_FACTION_MAP[f]])
        self.def_civ_var.set(self._def_key_to_label["english"])

    @staticmethod
    def _format_age_rule_summary(round_val: int, on_battle: bool, shop_val: int) -> str:
        parts = []
        if round_val > 0:
            parts.append(f"第 {round_val} 回合{'进战上本' if on_battle else '立即'}")
        if shop_val > 0:
            parts.append(f"商店 {shop_val} 级")
        return " / ".join(parts) if parts else "已禁用"

    def _refresh_age_rule_summaries(self):
        if not hasattr(self, "age_rule_vars"):
            return
        for _k, (r_var, b_var, s_var, sum_lbl) in self.age_rule_vars.items():
            try:
                rv = int(float(r_var.get()))
                sv = int(float(s_var.get()))
                sum_lbl.configure(
                    text=self._format_age_rule_summary(rv, bool(b_var.get()), sv),
                    fg=GREEN,
                )
            except Exception:
                sum_lbl.configure(text="请输入整数", fg=WARN)

    def _save_age_rules(self):
        try:
            parsed: dict[str, dict[str, int | bool]] = {}
            for age_key, (r_var, b_var, s_var, _lbl) in self.age_rule_vars.items():
                rv = int(float(r_var.get()))
                sv = int(float(s_var.get()))
                if not (0 <= rv <= 15):
                    raise ValueError(f"时代 {age_key} 触发回合必须在 0 ~ 15 之间")
                if not (0 <= sv <= 6):
                    raise ValueError(f"时代 {age_key} 商店等级必须在 0 ~ 6 之间")
                parsed[age_key] = {
                    "round": rv,
                    "on_battle": bool(b_var.get()),
                    "shop_level": sv,
                }
            self.cfg.age_rules = normalize_age_rules(parsed)
            self.cfg.save()
            self._refresh_age_rule_summaries()
            self._log("时代演进规则已保存并生效")
        except Exception as exc:
            messagebox.showerror("时代规则错误", str(exc), parent=self.r)

    def _reset_age_rules(self):
        for age_key, (r_var, b_var, s_var, _lbl) in self.age_rule_vars.items():
            d = DEFAULT_AGE_RULES[age_key]
            r_var.set(str(d["round"]))
            b_var.set(bool(d["on_battle"]))
            s_var.set(str(d["shop_level"]))
        self._refresh_age_rule_summaries()
        self._log("已填入默认时代规则，点击「保存时代规则」生效")

    def _save_curve(self):
        try:
            for k, var in self.curve_vars.items():
                cur = getattr(self.cfg, k)
                setattr(self.cfg, k, int(float(var.get())) if isinstance(cur, int) else float(var.get()))
            self.cfg.save()
            self.redraw_curve()
            self._log("曲线与防抖参数已保存")
        except Exception as exc:
            messagebox.showerror("参数错误", str(exc), parent=self.r)

    def _save_ocr(self):
        try:
            self.cfg.window_title = self.win_title_var.get().strip()
            self.cfg.screencap_method = self.sc_method_var.get()
            self.cfg.enemy_mode = self.enemy_mode_var.get()
            for k, var in self.reg_vars.items():
                arr = json.loads(var.get())
                if not isinstance(arr, list) or len(arr) != 4:
                    raise ValueError(f"{k} 必须是 4 个整数")
                self.cfg.regions[k] = [int(x) for x in arr]
            self.cfg.save()
            self.recognizer.sync_config(self.cfg)
            self._log("MaaFW 识别配置与 ROI 已保存")
        except Exception as exc:
            messagebox.showerror("配置错误", str(exc), parent=self.r)

    def _snip_region(self, key: str):
        hwnd = self.capturer.find_window(self.win_title_var.get().strip())
        if not hwnd:
            messagebox.showwarning("未找到窗口", "请先打开《明日方舟》窗口再框选区域", parent=self.r)
            return
        rect = self.capturer.client_rect_screen(hwnd)
        RegionSnipOverlay(self.r, rect, lambda box: self.reg_vars[key].set(json.dumps(box)))

    def _show_report(self, report, paths: dict[str, str]):
        txt = json.dumps(
            {
                "capture_method": report.capture_method,
                "mean_luma": round(report.mean_luma, 2),
                "is_black_frame": report.is_black_frame,
                "elapsed_ms": round(report.elapsed_ms, 1),
                "observation": asdict(report.observation),
                "save_draw": paths,
                "nodes": report.nodes,
            },
            ensure_ascii=False,
            indent=2,
        )
        self.ocr_out.configure(state="normal")
        self.ocr_out.delete("1.0", "end")
        self.ocr_out.insert("1.0", txt)
        self.ocr_out.configure(state="disabled")

    def _test_live_grab(self):
        report = self.recognizer.analyze_window(self.cfg)
        if report is None:
            messagebox.showwarning("抓图失败", "未找到游戏窗口或 MaaFW 截图失败", parent=self.r)
            return
        self._last_report = report
        paths = self.recorder.save(report, self.director.snapshot())
        self._show_report(report, paths)

    def _test_image_file(self):
        path = filedialog.askopenfilename(parent=self.r, filetypes=[("PNG/JPG", "*.png;*.jpg;*.jpeg")])
        if not path:
            return
        img = imread_unicode(Path(path))
        if img is None:
            return
        report = self.recognizer.analyze_image(img, self.cfg)
        if report is None:
            return
        self._last_report = report
        paths = self.recorder.save(report, self.director.snapshot())
        self._show_report(report, paths)

    def _loop(self):
        last_ping = 0.0
        while not self.stop_event.is_set():
            now = time.monotonic()
            if now - last_ping > 3.0:
                last_ping = now
                p_ok = self.client.ping()
                w_ok = self.recognizer.find_window_hwnd(self.cfg.window_title) is not None
                self.ui_queue.put(("health", (p_ok, w_ok)))

            latest_report = None
            if self.running_bridge:
                report = self.recognizer.analyze_window(self.cfg)
                if report is not None:
                    self._last_report = report
                    latest_report = report
                    self.ui_queue.put(("luma", (report.mean_luma, report.is_black_frame)))
                    self.obs_queue.put(report.observation)
                else:
                    self.obs_queue.put(Observation(timestamp=now, in_match=False, source="no_window"))

            all_acts = []
            while True:
                try:
                    obs = self.obs_queue.get_nowait()
                except queue.Empty:
                    break
                with self._director_lock:
                    acts = self.director.update(obs)
                    snap = self.director.snapshot()
                if acts:
                    all_acts.extend(acts)
                    try:
                        logs = execute_actions(self.client, acts)
                        for line in logs:
                            self.ui_queue.put(("log", line))
                    except Exception as exc:
                        self.ui_queue.put(("log", f"发送失败: {exc}"))
                self.ui_queue.put(("snap", snap))

            if latest_report is not None and self.cfg.save_draw:
                if all_acts or (now - self._last_save_draw_at >= self.cfg.save_draw_interval_sec):
                    self._last_save_draw_at = now
                    act_dicts = [{"kind": a.kind, "detail": a.detail} for a in all_acts]
                    self.recorder.save(latest_report, self.director.snapshot(), act_dicts)

            time.sleep(max(0.1, self.cfg.poll_interval_ms / 1000.0))

    def _poll_ui(self):
        while True:
            try:
                kind, payload = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "health":
                p_ok, w_ok = payload
                mode_lbl = (
                    "云端串流"
                    if self.client.cloud_mode
                    else {"managed": "内置引擎", "external": "外部端口", "none": "未连接"}.get(self.engine_mgr.mode, "未连接")
                )
                self.badge_player.configure(
                    text=f"引擎: {mode_lbl}" if p_ok else "引擎: 未连接",
                    fg=GREEN if p_ok else WARN,
                )
                self.badge_win.configure(
                    text="窗口: 已找到" if w_ok else "窗口: 未找到",
                    fg=GREEN if w_ok else MUTED,
                )
            elif kind == "luma":
                luma, is_black = payload
                self.badge_luma.configure(
                    text=f"画面: 黑屏({luma:.1f})" if is_black else f"画面: 正常({luma:.0f})",
                    fg=WARN if is_black else GREEN,
                )
            elif kind == "devices":
                devs = payload.get("devices", [])
                if devs:
                    self._devices = devs
                    names = [
                        "系统默认" if d["mode"] == "default" else ("虚拟声卡 (局域网)" if d["mode"] == "lan" else d.get("name", ""))
                        for d in devs
                    ]
                    self.out_combo["values"] = names
                    if names:
                        self.out_combo.current(0)
            elif kind == "log":
                self._log(payload)
            elif kind == "actions":
                try:
                    for line in execute_actions(self.client, payload):
                        self._log(line)
                except Exception as exc:
                    self._log(f"执行失败: {exc}")
            elif kind == "update_available":
                self._update_url = payload.get("release_url") or self._update_url
                latest = payload.get("latest_version", "")
                self.update_lbl.configure(
                    text=f"🔔 发现新版本 v{latest}（当前 v{APP_VERSION}）— 点击前往 GitHub Releases 下载更新"
                )
                self.update_bar.pack(fill="x", padx=20, pady=(0, 8), before=self.body)
            elif kind == "snap":
                s = payload
                phase_txt = {"prep": "准备阶段", "ready_wait": "已准备 (局势紧张)", "battle": "战斗阶段"}.get(s.confirmed_phase, "未在对局")
                if s.boss_active:
                    phase_txt += " (BOSS 拉满)"
                self.card_vars["phase"].configure(text=phase_txt)
                self.card_vars["round"].configure(text=f"回合 {s.confirmed_round}  ·  商店 {s.confirmed_shop_level} 级")
                civ_zh, civ_en, _ = AOE4_CIVS.get(s.current_civ, (s.current_civ, s.current_civ, ""))
                self.card_vars["civ"].configure(text=f"{civ_zh} ({civ_en})")
                roman = ["Ⅰ", "Ⅱ", "Ⅲ", "Ⅳ"][max(0, min(3, s.current_age - 1))]
                age_name = ["黑暗时代", "封建时代", "城堡时代", "帝王时代"][max(0, min(3, s.current_age - 1))]
                self.card_vars["age"].configure(text=f"{roman} {age_name}")
                self.card_vars["layer"].configure(text=LAYER_NAMES.get(s.current_layer, s.current_layer))
                self.card_vars["enemy"].configure(text=f"{s.smoothed_enemies:.1f}")
                self.int_bar["value"] = s.current_intensity
                self.int_val_lbl.configure(text=str(int(round(s.current_intensity))))
        self.r.after(120, self._poll_ui)

    def close(self):
        self.stop_event.set()
        self.telemetry.stop_and_flush()
        self.remote_player.stop()
        self.client.close_cloud_session()
        self.ingest.stop()
        self.engine_mgr.stop()
        self.r.destroy()
