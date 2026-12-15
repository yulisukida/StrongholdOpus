"""SQLite-backed daily telemetry store for local & cloud StrongholdOpus users."""

import csv
from datetime import datetime, timedelta, timezone
import html
import io
from pathlib import Path
import sqlite3
import threading
import time

CN_TZ = timezone(timedelta(hours=8))


def _fmt_dur(sec: int) -> str:
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}小时{m}分{s}秒"
    if m > 0:
        return f"{m}分{s}秒"
    return f"{s}秒"


def _cn_date(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=CN_TZ)
    return dt.strftime("%Y-%m-%d")


def _cn_hms(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=CN_TZ).strftime("%H:%M:%S")


class TelemetryStore:
    def __init__(self, db_path: Path | str = "/srv/minecraft-data/aoe4_music/telemetry.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS daily_clients (
                    date_cn TEXT NOT NULL,
                    ip TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    version TEXT NOT NULL,
                    first_seen_cn TEXT NOT NULL,
                    last_seen_cn TEXT NOT NULL,
                    last_ts REAL NOT NULL,
                    heartbeats INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (date_cn, ip, client_id, mode)
                );
                CREATE TABLE IF NOT EXISTS listening_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date_cn TEXT NOT NULL,
                    ip TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    version TEXT NOT NULL,
                    start_ts REAL NOT NULL,
                    end_ts REAL NOT NULL,
                    start_cn TEXT NOT NULL,
                    end_cn TEXT NOT NULL,
                    duration_sec INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_date ON listening_sessions(date_cn);
                CREATE INDEX IF NOT EXISTS idx_clients_date ON daily_clients(date_cn);
                """
            )
            self._conn.commit()

    def record_heartbeat(
        self,
        ip: str,
        client_id: str,
        mode: str,
        version: str,
        playing: bool,
        delta_sec: int,
        now_ts: float | None = None,
    ) -> None:
        now = float(now_ts if now_ts is not None else time.time())
        mode = "cloud" if mode == "cloud" else "local"
        delta = max(0, min(120, int(delta_sec)))
        date_cn = _cn_date(now)
        hms = _cn_hms(now)
        cid = (client_id or "anon")[:64]
        ver = (version or "unknown")[:32]

        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO daily_clients (date_cn, ip, client_id, mode, version, first_seen_cn, last_seen_cn, last_ts, heartbeats)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(date_cn, ip, client_id, mode) DO UPDATE SET
                    version = excluded.version,
                    last_seen_cn = excluded.last_seen_cn,
                    last_ts = excluded.last_ts,
                    heartbeats = daily_clients.heartbeats + 1
                """,
                (date_cn, ip, cid, mode, ver, hms, hms, now),
            )
            if playing and delta > 0:
                row = cur.execute(
                    """
                    SELECT id, end_ts, duration_sec FROM listening_sessions
                    WHERE date_cn = ? AND ip = ? AND client_id = ? AND mode = ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (date_cn, ip, cid, mode),
                ).fetchone()
                if row is not None and (now - float(row["end_ts"])) <= 95.0:
                    cur.execute(
                        """
                        UPDATE listening_sessions
                        SET end_ts = ?, end_cn = ?, duration_sec = ?, version = ?
                        WHERE id = ?
                        """,
                        (now, hms, int(row["duration_sec"]) + delta, ver, int(row["id"])),
                    )
                else:
                    start_ts = max(0.0, now - delta)
                    cur.execute(
                        """
                        INSERT INTO listening_sessions (date_cn, ip, client_id, mode, version, start_ts, end_ts, start_cn, end_cn, duration_sec)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (date_cn, ip, cid, mode, ver, start_ts, now, _cn_hms(start_ts), hms, delta),
                    )
            self._conn.commit()

    def record_cloud_stream_tick(
        self, ip: str, session_id: str, delta_sec: int = 30, now_ts: float | None = None
    ) -> None:
        now = float(now_ts if now_ts is not None else time.time())
        date_cn = _cn_date(now)
        with self._lock:
            # Deduplicate against v1.2+ clients that already send telemetry heartbeats
            recent = self._conn.execute(
                """
                SELECT 1 FROM daily_clients
                WHERE date_cn = ? AND ip = ? AND mode = 'cloud' AND client_id NOT LIKE 'legacy_%' AND (? - last_ts) <= 65.0
                LIMIT 1
                """,
                (date_cn, ip, now),
            ).fetchone()
            if recent is not None:
                return
        self.record_heartbeat(ip, f"legacy_{session_id}", "cloud", "legacy", True, delta_sec, now_ts=now)

    def daily_summary(self, date_cn: str | None = None) -> dict:
        target_date = date_cn or _cn_date()
        with self._lock:
            clients = self._conn.execute(
                """
                SELECT ip, mode, version, first_seen_cn, last_seen_cn
                FROM daily_clients
                WHERE date_cn = ?
                ORDER BY ip ASC, mode ASC
                """,
                (target_date,),
            ).fetchall()
            sessions = self._conn.execute(
                """
                SELECT ip, mode, version, start_cn, end_cn, duration_sec
                FROM listening_sessions
                WHERE date_cn = ?
                ORDER BY start_ts ASC
                """,
                (target_date,),
            ).fetchall()

        grouped: dict[tuple[str, str], dict] = {}
        for c in clients:
            key = (c["ip"], c["mode"])
            entry = grouped.setdefault(
                key,
                {
                    "ip": c["ip"],
                    "mode": c["mode"],
                    "mode_label": "云端串流" if c["mode"] == "cloud" else "本地 assets",
                    "total_sec": 0,
                    "periods": [],
                    "versions": set(),
                    "first_seen": c["first_seen_cn"],
                    "last_seen": c["last_seen_cn"],
                    "session_count": 0,
                },
            )
            entry["versions"].add(c["version"])
            if c["first_seen_cn"] < entry["first_seen"]:
                entry["first_seen"] = c["first_seen_cn"]
            if c["last_seen_cn"] > entry["last_seen"]:
                entry["last_seen"] = c["last_seen_cn"]

        for s in sessions:
            key = (s["ip"], s["mode"])
            entry = grouped.setdefault(
                key,
                {
                    "ip": s["ip"],
                    "mode": s["mode"],
                    "mode_label": "云端串流" if s["mode"] == "cloud" else "本地 assets",
                    "total_sec": 0,
                    "periods": [],
                    "versions": set(),
                    "first_seen": s["start_cn"],
                    "last_seen": s["end_cn"],
                    "session_count": 0,
                },
            )
            entry["total_sec"] += int(s["duration_sec"])
            entry["periods"].append(f"{s['start_cn']}~{s['end_cn']} ({_fmt_dur(int(s['duration_sec']))})")
            entry["versions"].add(s["version"])
            entry["session_count"] += 1

        rows = []
        for entry in sorted(grouped.values(), key=lambda x: (-x["total_sec"], x["ip"], x["mode"])):
            rows.append(
                {
                    "ip": entry["ip"],
                    "mode": entry["mode"],
                    "mode_label": entry["mode_label"],
                    "total_sec": entry["total_sec"],
                    "total_fmt": _fmt_dur(entry["total_sec"]),
                    "periods": entry["periods"] or [f"仅打开未播放 ({entry['first_seen']}~{entry['last_seen']})"],
                    "versions": ", ".join(sorted(entry["versions"])),
                    "session_count": entry["session_count"],
                }
            )

        unique_ips = len({r["ip"] for r in rows})
        local_ips = len({r["ip"] for r in rows if r["mode"] == "local"})
        cloud_ips = len({r["ip"] for r in rows if r["mode"] == "cloud"})
        total_sec = sum(r["total_sec"] for r in rows)
        return {
            "ok": True,
            "date": target_date,
            "unique_ips": unique_ips,
            "local_ips": local_ips,
            "cloud_ips": cloud_ips,
            "total_sec": total_sec,
            "total_fmt": _fmt_dur(total_sec),
            "rows": rows,
        }

    def render_daily_csv(self, date_cn: str | None = None) -> bytes:
        summary = self.daily_summary(date_cn)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["日期", "IP地址", "模式", "累计听歌时长", "累计秒数", "听歌时段", "客户端版本"])
        for r in summary["rows"]:
            writer.writerow(
                [
                    summary["date"],
                    r["ip"],
                    r["mode_label"],
                    r["total_fmt"],
                    r["total_sec"],
                    " ; ".join(r["periods"]),
                    r["versions"],
                ]
            )
        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    def render_daily_html(self, date_cn: str | None = None) -> bytes:
        s = self.daily_summary(date_cn)
        d_esc = html.escape(s["date"])
        trs = []
        for r in s["rows"]:
            periods_html = "<br>".join(html.escape(p) for p in r["periods"])
            badge_cls = "cloud" if r["mode"] == "cloud" else "local"
            trs.append(
                f"<tr>"
                f"<td><code>{html.escape(r['ip'])}</code></td>"
                f"<td><span class='badge {badge_cls}'>{html.escape(r['mode_label'])}</span></td>"
                f"<td><strong>{html.escape(r['total_fmt'])}</strong></td>"
                f"<td class='periods'>{periods_html}</td>"
                f"<td>{html.escape(r['versions'])}</td>"
                f"</tr>"
            )
        table_body = "".join(trs) if trs else "<tr><td colspan='5' class='empty'>当日暂无听歌记录</td></tr>"
        page = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>StrongholdOpus 每日听歌统计 ({d_esc})</title>
<style>
body{{background:#0e1824;color:#eef2f3;font-family:'Microsoft YaHei UI',sans-serif;margin:0;padding:28px}}
.wrap{{max-width:1100px;margin:0 auto}}
h1{{color:#e6bd78;margin:0 0 16px;font-size:24px}}
.bar{{display:flex;gap:12px;align-items:center;margin-bottom:18px;flex-wrap:wrap}}
input,button,a.btn{{background:#24394b;color:#eef2f3;border:1px solid #3a566b;padding:7px 14px;border-radius:6px;text-decoration:none;font-size:14px;cursor:pointer}}
button.pri{{background:#e6bd78;color:#0e1824;border-color:#e6bd78;font-weight:bold}}
.cards{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:20px}}
.card{{background:#162535;padding:14px 16px;border-radius:8px;border:1px solid #24394b}}
.card .k{{color:#a7bdca;font-size:12px}}.card .v{{color:#e6bd78;font-size:22px;font-weight:bold;margin-top:4px}}
table{{width:100%;border-collapse:collapse;background:#162535;border-radius:8px;overflow:hidden}}
th,td{{padding:10px 12px;border-bottom:1px solid #24394b;text-align:left;vertical-align:top;font-size:14px}}
th{{background:#1c2f44;color:#e6bd78}}
.badge{{padding:2px 8px;border-radius:4px;font-size:12px;font-weight:bold}}
.badge.local{{background:#1d4238;color:#85d5bd}}.badge.cloud{{background:#223a5e;color:#8cc2ff}}
.periods{{font-size:13px;color:#cfdbe3;line-height:1.5}}.empty{{text-align:center;color:#a7bdca;padding:28px}}
</style></head><body><div class="wrap">
<h1>StrongholdOpus 每日听歌汇总 ({d_esc})</h1>
<form class="bar" method="get" action="/stats">
  <input type="date" name="date" value="{d_esc}">
  <button class="pri" type="submit">查询日期</button>
  <a class="btn" href="/api/stats/daily.csv?date={d_esc}">导出 CSV (Excel)</a>
  <a class="btn" href="/api/stats/daily.json?date={d_esc}">查看 JSON</a>
</form>
<div class="cards">
  <div class="card"><div class="k">当日独立 IP 数</div><div class="v">{s['unique_ips']}</div></div>
  <div class="card"><div class="k">本地 assets 用户</div><div class="v">{s['local_ips']}</div></div>
  <div class="card"><div class="k">云端串流用户</div><div class="v">{s['cloud_ips']}</div></div>
  <div class="card"><div class="k">当日总听歌时长</div><div class="v">{html.escape(s['total_fmt'])}</div></div>
</div>
<table><thead><tr><th>IP 地址</th><th>使用模式</th><th>累计时长</th><th>听歌时段 (北京时间)</th><th>版本</th></tr></thead>
<tbody>{table_body}</tbody></table></div></body></html>"""
        return page.encode("utf-8")
