import os
import re
import time
from datetime import datetime
from src.data.storage import CACHE_DIR, LOG_FILE

_TRACKING_PATTERN = re.compile(r'Tracking: (.+?) is active\.')


def _parse_tracking_payload(raw_payload):
    """Split optional 'Name | Path' format while remaining compatible with old logs."""
    if ' | ' in raw_payload:
        name, path = raw_payload.rsplit(' | ', 1)
        return name.strip(), path.strip()
    return raw_payload.strip(), ""


def _normalize(text):
    return re.sub(r'[^a-z0-9]', '', text.lower())


def _build_icon_index(cache_dir=CACHE_DIR):
    """Map normalized exe base names to cached PNG icon paths."""
    index = {}
    if not os.path.isdir(cache_dir):
        return index
    try:
        for fname in os.listdir(cache_dir):
            if not fname.lower().endswith('.png'):
                continue
            stem = fname[:-4]  # strip .png
            if stem.lower().endswith('.exe'):
                stem = stem[:-4]  # strip .exe
            index[_normalize(stem)] = os.path.join(cache_dir, fname)
    except OSError:
        pass
    return index


def find_cached_icon(app_name, icon_index=None):
    if icon_index is None:
        icon_index = _build_icon_index()
    key = _normalize(app_name)
    if key in icon_index:
        return icon_index[key]
    for k, path in icon_index.items():
        if key and (key in k or k in key):
            return path
    return ""


def scan_log_file(log_path=LOG_FILE):
    """
    Stream-parse tracker_debug.log line by line (safe for 800k+ lines).
    Supports both legacy 'Tracking: <name> is active.' and
    new 'Tracking: <name> | <path> is active.' entries.
    """
    t0 = time.perf_counter()
    if not os.path.exists(log_path):
        return {
            "exists": False,
            "log_path": log_path,
            "total_lines": 0,
            "elapsed_seconds": 0.0,
            "apps": [],
        }

    counts = {}
    first_seen = {}
    last_seen = {}
    paths = {}
    total_lines = 0

    pattern = _TRACKING_PATTERN
    with open(log_path, 'r', encoding='utf-8', errors='replace') as f:
        for line in f:
            total_lines += 1
            if 'is active.' not in line:
                continue
            match = pattern.search(line)
            if not match:
                continue
            name, exe_path = _parse_tracking_payload(match.group(1))
            if not name:
                continue
            counts[name] = counts.get(name, 0) + 1
            if exe_path:
                paths[name] = exe_path
            ts = line[:19] if len(line) >= 19 else ""
            if name not in first_seen:
                first_seen[name] = ts
            last_seen[name] = ts

    icon_index = _build_icon_index()
    apps = []
    for name in sorted(counts.keys(), key=lambda n: counts[n], reverse=True):
        apps.append({
            "name": name,
            "total_time_seconds": counts[name],
            "first_seen": first_seen.get(name, ""),
            "last_seen": last_seen.get(name, ""),
            "suggested_path": paths.get(name, ""),
            "suggested_icon": find_cached_icon(name, icon_index),
        })

    return {
        "exists": True,
        "log_path": log_path,
        "total_lines": total_lines,
        "elapsed_seconds": time.perf_counter() - t0,
        "apps": apps,
    }


def extract_sessions_from_log(log_path=LOG_FILE, gap_seconds=60):
    """
    Reconstruct gameplay sessions from tracker_debug.log.
    Consecutive log ticks for the same app within `gap_seconds` are merged
    into a single session.
    """
    t0 = time.perf_counter()
    if not os.path.exists(log_path):
        return {
            "exists": False,
            "total_lines": 0,
            "elapsed_seconds": 0.0,
            "sessions": [],
        }

    open_sessions = {}  # name -> dict
    completed = []
    total_lines = 0
    pattern = _TRACKING_PATTERN

    with open(log_path, 'r', encoding='utf-8', errors='replace') as f:
        for line in f:
            total_lines += 1
            if 'is active.' not in line or len(line) < 19:
                continue
            match = pattern.search(line)
            if not match:
                continue
            name, exe_path = _parse_tracking_payload(match.group(1))
            if not name:
                continue
            ts_str = line[:19]
            try:
                ts_dt = datetime.strptime(ts_str, '%Y-%m-%d %H:%M:%S')
            except ValueError:
                continue

            cur = open_sessions.get(name)
            if cur is None:
                open_sessions[name] = {
                    "name": name,
                    "path": exe_path,
                    "start_dt": ts_dt,
                    "end_dt": ts_dt,
                    "ticks": 1,
                }
            else:
                gap = (ts_dt - cur["end_dt"]).total_seconds()
                if 0 <= gap <= gap_seconds:
                    cur["end_dt"] = ts_dt
                    cur["ticks"] += 1
                    if exe_path and not cur["path"]:
                        cur["path"] = exe_path
                else:
                    completed.append({
                        "app_id": "",
                        "name": cur["name"],
                        "path": cur["path"],
                        "start": cur["start_dt"].strftime('%Y-%m-%d %H:%M:%S'),
                        "end": cur["end_dt"].strftime('%Y-%m-%d %H:%M:%S'),
                        "duration_seconds": max(1, cur["ticks"]),
                    })
                    open_sessions[name] = {
                        "name": name,
                        "path": exe_path,
                        "start_dt": ts_dt,
                        "end_dt": ts_dt,
                        "ticks": 1,
                    }

    for cur in open_sessions.values():
        completed.append({
            "app_id": "",
            "name": cur["name"],
            "path": cur["path"],
            "start": cur["start_dt"].strftime('%Y-%m-%d %H:%M:%S'),
            "end": cur["end_dt"].strftime('%Y-%m-%d %H:%M:%S'),
            "duration_seconds": max(1, cur["ticks"]),
        })

    completed.sort(key=lambda s: s["start"])
    return {
        "exists": True,
        "total_lines": total_lines,
        "elapsed_seconds": time.perf_counter() - t0,
        "sessions": completed,
    }
