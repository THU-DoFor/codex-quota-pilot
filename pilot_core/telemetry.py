"""Aggregated, local-calendar statistics from the desktop's read-only SQLite DB."""

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

from .paths import codex_home


def read_telemetry(db_path=None):
    path = Path(db_path) if db_path is not None else codex_home() / "state_5.sqlite"
    stats = dict(available=False, projects_count=0, today_active_sessions=0,
                 daily_counts_7d=[0] * 7, model=None, reasoning_effort=None, tokens_used=0)
    if not path.is_file():
        return stats
    today = date.today()
    days = [(today - timedelta(days=i)).isoformat() for i in reversed(range(7))]
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("BEGIN")  # Use one WAL snapshot across all counters.
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "projects" in tables:
                stats["projects_count"] = db.execute("SELECT count(*) FROM projects").fetchone()[0]
            cols = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            if not cols:
                return stats
            mains = " WHERE coalesce(source,'') NOT LIKE '%subagent%'" if "source" in cols else ""
            if "projects" not in tables and "cwd" in cols:
                stats["projects_count"] = db.execute("SELECT count(DISTINCT cwd) FROM threads" + mains).fetchone()[0]
            if "tokens_used" in cols:
                stats["tokens_used"] = db.execute("SELECT coalesce(sum(tokens_used),0) FROM threads" + mains).fetchone()[0]
            if "updated_at" in cols:
                timestamp = "updated_at"
            elif "updated_at_ms" in cols:
                timestamp = "(updated_at_ms / 1000)"
            else:
                return stats
            model = "model" if "model" in cols else "NULL"
            effort = "reasoning_effort" if "reasoning_effort" in cols else "NULL"
            latest = db.execute(f"SELECT {model}, {effort} FROM threads{mains} ORDER BY {timestamp} DESC LIMIT 1").fetchone()
            if latest:
                stats["model"], stats["reasoning_effort"] = latest
            join = " AND " if mains else " WHERE "
            counts = dict(db.execute(
                f"SELECT date({timestamp}, 'unixepoch', 'localtime'), count(*) FROM threads{mains}{join}"
                f"{timestamp} >= strftime('%s', ?, 'utc') + 0 GROUP BY 1", (days[0],)))
            stats["daily_counts_7d"] = [counts.get(day, 0) for day in days]
            stats["today_active_sessions"] = stats["daily_counts_7d"][-1]
            stats["available"] = True
    except (sqlite3.Error, OSError):
        pass
    return stats


def recorded_quota(home, account_id):
    """Find a recent official token_count event in a matching account's rollout.

    Offscreen rendering can use this dated snapshot during an outage. Do not
    attribute unowned legacy sessions or other limit buckets to the account.
    """
    from .models import normalize_rate_limits

    home = Path(home).resolve()
    if not account_id or not (home / "state_5.sqlite").is_file():
        return None
    try:
        with closing(sqlite3.connect((home / "state_5.sqlite").as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            rows = db.execute(
                "SELECT rollout_path FROM threads WHERE creator_account_id = ? "
                "AND source NOT LIKE '%subagent%' ORDER BY updated_at DESC LIMIT 6", (account_id,)).fetchall()
    except sqlite3.Error:
        return None
    latest = None
    for (name,) in rows:
        if not name:
            continue
        path = Path(name).resolve()
        if not any(path.is_relative_to(home / folder) for folder in ("sessions", "archived_sessions")):
            continue
        try:
            with path.open("rb") as handle:
                offset = max(0, path.stat().st_size - 2 * 1024 * 1024)
                handle.seek(offset)
                if offset:
                    handle.readline(2 * 1024 * 1024)
                lines = handle.read(2 * 1024 * 1024).splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if b'"token_count"' not in line or b'"rate_limits"' not in line:
                continue
            try:
                event = json.loads(line)
                payload = event["payload"]
                if event["type"] != "event_msg" or payload["type"] != "token_count":
                    continue
                limit = payload["rate_limits"]
                if not limit or limit.get("limit_id") not in ("codex", None):
                    continue
                stamp = int(datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).timestamp())
                windows = {}
                for key in ("primary", "secondary"):
                    item = limit.get(key)
                    if item and isinstance(item.get("used_percent"), (int, float)):
                        windows[key] = dict(usedPercent=item["used_percent"],
                                            windowDurationMins=item.get("window_minutes"), resetsAt=item.get("resets_at"))
                if not windows:
                    continue
                if latest is None or stamp > latest["fetched_at"]:
                    latest = normalize_rate_limits({"accountId": account_id, "rateLimits": {
                        **windows, "planType": limit.get("plan_type"), "credits": limit.get("credits")}})
                    latest.update(stale=True, fetched_at=stamp, source="session_log")
                break
            except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError):
                continue
    return latest
