"""CLI & GUI launcher for standalone Stronghold Protocol <-> AoE4Music player."""

import argparse
import ctypes
from dataclasses import asdict
import json
from pathlib import Path
import queue
import time
import tkinter as tk

from stronghold_bridge.config import BridgeConfig
from stronghold_bridge.engine_manager import AoE4EngineManager
from stronghold_bridge.gui import StrongholdBridgeApp, execute_actions
from stronghold_bridge.ingest_server import IngestServer
from stronghold_bridge.maa_engine import DebugDrawRecorder, MaaStrongholdRecognizer, imread_unicode
from stronghold_bridge.player_client import AoE4PlayerClient
from stronghold_bridge.state_machine import StrongholdDirector


def run_headless(cfg: BridgeConfig, dry_run: bool, no_engine: bool) -> None:
    mgr = AoE4EngineManager(cfg.player_host, cfg.player_port)
    if not dry_run and not no_engine and cfg.auto_start_engine:
        ok, msg = mgr.ensure_started(cfg.audio_dir, cfg.wrapper_exe)
        print(msg)

    client = AoE4PlayerClient(cfg.player_host, cfg.player_port, dry_run=dry_run)
    director = StrongholdDirector(cfg)
    recognizer = MaaStrongholdRecognizer(cfg)
    recorder = DebugDrawRecorder(cfg.max_debug_frames)
    obs_q: queue.Queue = queue.Queue()
    ingest = IngestServer(cfg.ingest_port, obs_q, director.snapshot)
    if cfg.ingest_enabled:
        ingest.start()
    print(f"Stronghold Bridge headless started (dry_run={dry_run}, save_draw={cfg.save_draw})")
    last_save = 0.0
    try:
        while True:
            now = time.monotonic()
            report = recognizer.analyze_window(cfg)
            if report is not None:
                obs_q.put(report.observation)
                if cfg.save_draw and (now - last_save >= cfg.save_draw_interval_sec):
                    last_save = now
                    recorder.save(report, director.snapshot())
            while not obs_q.empty():
                acts = director.update(obs_q.get_nowait())
                if acts:
                    for line in execute_actions(client, acts):
                        print(line)
            time.sleep(max(0.1, cfg.poll_interval_ms / 1000.0))
    except KeyboardInterrupt:
        pass
    finally:
        ingest.stop()
        mgr.stop()


def main():
    parser = argparse.ArgumentParser(description="Stronghold Protocol <-> AoE4Music (MaaFramework)")
    parser.add_argument("--dry-run", action="store_true", help="Do not send HTTP commands to AoE4Music")
    parser.add_argument("--headless", action="store_true", help="Run without GUI")
    parser.add_argument("--no-engine", action="store_true", help="Do not auto-start built-in AoE4 engine")
    parser.add_argument("--test-image", type=str, default="", help="Run MaaFW OCR + save_draw on one screenshot")
    args = parser.parse_args()

    cfg = BridgeConfig.load()
    if args.test_image:
        img = imread_unicode(Path(args.test_image))
        if img is None:
            raise FileNotFoundError(args.test_image)
        rec = MaaStrongholdRecognizer(cfg)
        report = rec.analyze_image(img, cfg)
        paths = DebugDrawRecorder(cfg.max_debug_frames).save(report)
        print(json.dumps({"observation": asdict(report.observation), "save_draw": paths}, ensure_ascii=False, indent=2))
        return

    if args.headless:
        run_headless(cfg, args.dry_run, args.no_engine)
        return

    ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    StrongholdBridgeApp(root, dry_run=args.dry_run, start_engine=not args.no_engine)
    root.mainloop()


if __name__ == "__main__":
    main()
