import os
import re
import time
from datetime import datetime
from src.data.storage import CACHE_DIR, LOG_FILE, display_name, find_logged_games

# Up to 1.0.0 the log had one line per second of play. Later versions write
# checkpoints with the accumulated seconds of the session.
_TRACKING_PATTERN = re.compile(r'Tracking: (.+?) is active\.')
_SESSION_PATTERN = re.compile(
    r'Session: start=(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) '
    r'end=(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) seconds=(\d+)(?: id=(\S+))? app=(.+)$'
)


class ScanCancelled(Exception):
    """Raised when the caller asks to stop reading the log."""


def format_session_log(name, path, start_dt, end_dt, seconds, app_id=""):
    return (
        f"Session: start={start_dt:%Y-%m-%d %H:%M:%S} end={end_dt:%Y-%m-%d %H:%M:%S} "
        f"seconds={int(seconds)}{f' id={app_id}' if app_id else ''} app={name} | {path}"
    )


def _iter_lines(f, should_stop):
    for number, line in enumerate(f):
        if should_stop is not None and number % 5000 == 0 and should_stop():
            raise ScanCancelled()
        yield line


def _parse_session_line(line):
    match = _SESSION_PATTERN.search(line.rstrip())
    if not match:
        return None
    start, end, seconds, app_id, payload = match.groups()
    name, path = _parse_tracking_payload(payload)
    if not name:
        return None
    return {
        "app_id": app_id or "", "name": name, "path": path,
        "start": start, "end": end, "duration_seconds": int(seconds),
    }


def _keep_longest(checkpoints, session):
    """Later checkpoints of one session replace the earlier ones."""
    key = (session["app_id"] or session["name"], session["start"])
    known = checkpoints.get(key)
    if known is None or session["duration_seconds"] > known["duration_seconds"]:
        checkpoints[key] = session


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
            stem = re.sub(r'\.exe-[0-9a-f]{10}$', '', stem, flags=re.IGNORECASE)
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


def scan_log_file(log_path=LOG_FILE, should_stop=None):
    """
    Stream-parse tracker_debug.log line by line (safe for 800k+ lines).
    Supports the per-second 'Tracking: ...' entries and 'Session: ...' checkpoints.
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
    checkpoints = {}
    total_lines = 0

    pattern = _TRACKING_PATTERN
    with open(log_path, 'r', encoding='utf-8', errors='replace') as f:
        for line in _iter_lines(f, should_stop):
            total_lines += 1
            if 'Session: ' in line:
                session = _parse_session_line(line)
                if session:
                    _keep_longest(checkpoints, session)
                    continue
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

    # The same game may be in the log with an id, without one, or with an older name
    owners = {}

    def owner(app_id, name):
        if (app_id, name) not in owners:
            games = find_logged_games(app_id, name)
            owners[app_id, name] = games[0] if games else None
        return owners[app_id, name]

    resolved = {}
    for s in checkpoints.values():
        game = owner(s["app_id"], s["name"])
        _keep_longest(resolved, {**s, "app_id": game["id"] if game else s["app_id"]})

    for values, merge in ((counts, lambda a, b: a + b), (first_seen, min), (last_seen, max),
                          (paths, lambda a, b: b)):
        for name in list(values):
            game = owner("", name)
            key = game["id"] if game else name
            if key != name:
                value = values.pop(name)
                values[key] = merge(values[key], value) if key in values else value
    titles = {g["id"]: g for g in owners.values() if g}

    for s in resolved.values():
        name = s["app_id"] or s["name"]
        if s["app_id"] and s["app_id"] not in titles:
            titles[s["app_id"]] = {"id": s["app_id"], "name": s["name"]}
        counts[name] = counts.get(name, 0) + s["duration_seconds"]
        if s["path"]:
            paths[name] = s["path"]
        first_seen[name] = min(first_seen.get(name) or s["start"], s["start"])
        last_seen[name] = max(last_seen.get(name, ""), s["end"])

    icon_index = _build_icon_index()
    apps = []
    for name in sorted(counts.keys(), key=lambda n: counts[n], reverse=True):
        game = titles.get(name)
        apps.append({
            "app_id": game["id"] if game else "",
            "name": game["name"] if game else name,
            "title": display_name(game) if game else name,
            "total_time_seconds": counts[name],
            "first_seen": first_seen.get(name, ""),
            "last_seen": last_seen.get(name, ""),
            "suggested_path": paths.get(name, ""),
            "suggested_icon": find_cached_icon(game["name"] if game else name, icon_index),
        })

    return {
        "exists": True,
        "log_path": log_path,
        "total_lines": total_lines,
        "elapsed_seconds": time.perf_counter() - t0,
        "apps": apps,
    }


def extract_sessions_from_log(log_path=LOG_FILE, gap_seconds=60, should_stop=None):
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
    checkpoints = {}
    total_lines = 0
    pattern = _TRACKING_PATTERN

    with open(log_path, 'r', encoding='utf-8', errors='replace') as f:
        for line in _iter_lines(f, should_stop):
            total_lines += 1
            if 'Session: ' in line:
                session = _parse_session_line(line)
                if session:
                    _keep_longest(checkpoints, session)
                    continue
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

    completed.extend(checkpoints.values())
    completed.sort(key=lambda s: s["start"])
    return {
        "exists": True,
        "total_lines": total_lines,
        "elapsed_seconds": time.perf_counter() - t0,
        "sessions": completed,
    }
