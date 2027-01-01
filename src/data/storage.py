import json
import logging
import os
import shutil
import threading
import time
import uuid
import sys
from datetime import datetime, timedelta

def get_app_path():
    """Folder that holds the program itself (exe folder, or the project root)."""
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def get_base_path():
    """
    Folder that holds user data: %LOCALAPPDATA%\\FlingerinoTracker, the same for every
    copy of the program. FLINGERINO_HOME overrides it (e.g. for tests).
    """
    local = os.environ.get('LOCALAPPDATA') or os.path.join(os.path.expanduser('~'), 'AppData', 'Local')
    return os.environ.get('FLINGERINO_HOME') or os.path.join(local, 'FlingerinoTracker')


def get_resource_path(relative_path):
    """Resolve bundled resource paths (works both from source and PyInstaller)."""
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(get_app_path(), relative_path)


BASE_PATH = get_base_path()
DATA_DIR = os.path.join(BASE_PATH, 'data')
DATA_FILE = os.path.join(DATA_DIR, 'apps.json')
SESSIONS_FILE = os.path.join(DATA_DIR, 'sessions.json')
REMOVED_FILE = os.path.join(DATA_DIR, 'removed_apps.json')
BACKUP_DIR = os.path.join(DATA_DIR, 'backups')
CACHE_DIR = os.path.join(BASE_PATH, 'cache')
LOG_FILE = os.path.join(BASE_PATH, 'tracker_debug.log')

MAX_DAILY_BACKUPS = 30

IO_RETRIES = 5
IO_RETRY_DELAY = 0.1

_storage_lock = threading.RLock()
_notices = []


def pop_storage_notices():
    """Return (and clear) user-facing messages about data recovery."""
    with _storage_lock:
        messages = list(_notices)
        _notices.clear()
        return messages


def normalize_path(path):
    """Canonical form for comparing Windows paths (Qt uses '/', psutil uses '\\')."""
    path = (path or "").strip()
    return os.path.normcase(os.path.normpath(path)) if path else ""


def _retry_io(func, *args):
    """Retry briefly when a file is locked (antivirus, backup tools)."""
    for attempt in range(IO_RETRIES):
        try:
            return func(*args)
        except FileNotFoundError:
            raise
        except OSError:
            if attempt == IO_RETRIES - 1:
                raise
            time.sleep(IO_RETRY_DELAY)


def _get_backup_file(path=None):
    return (path or DATA_FILE) + '.bak'


def _read_json_list(path, key):
    with open(path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise ValueError(f"Invalid {os.path.basename(path)} structure")
    return data[key]


def _atomic_write_json(path, payload):
    data_dir = os.path.dirname(path)
    os.makedirs(data_dir, exist_ok=True)
    tmp_path = path + '.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, indent=4, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    _retry_io(os.replace, tmp_path, path)


def _create_daily_backup(path, prefix):
    """Create one rotating backup snapshot per day and prune old backups."""
    if not os.path.exists(path):
        return
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        today_str = datetime.now().strftime('%Y-%m-%d')
        daily_path = os.path.join(BACKUP_DIR, f"{prefix}-{today_str}.json")
        if not os.path.exists(daily_path):
            shutil.copy2(path, daily_path)

            # Prune older backups for this prefix
            candidates = sorted(
                f for f in os.listdir(BACKUP_DIR)
                if f.startswith(f"{prefix}-") and f.endswith(".json")
            )
            excess = len(candidates) - MAX_DAILY_BACKUPS
            for old_name in candidates[:max(0, excess)]:
                try:
                    os.remove(os.path.join(BACKUP_DIR, old_name))
                except OSError:
                    pass
    except OSError:
        pass


def _backup_candidates(path, prefix):
    """Backups to try, newest first: the .bak file, then the daily snapshots."""
    candidates = [_get_backup_file(path)]
    if os.path.isdir(BACKUP_DIR):
        candidates += [
            os.path.join(BACKUP_DIR, f)
            for f in sorted(os.listdir(BACKUP_DIR), reverse=True)
            if f.startswith(f"{prefix}-") and f.endswith(".json")
        ]
    return [c for c in candidates if os.path.exists(c)]


def _load_list_safe(path, key):
    """
    Load a list, restoring it from backups only if the file is really corrupt.
    A file that is merely locked raises OSError, so it is never mistaken for
    an empty list and overwritten.
    """
    if os.path.exists(path):
        try:
            return _retry_io(_read_json_list, path, key)
        except ValueError:  # includes JSONDecodeError and UnicodeDecodeError
            stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
            _retry_io(os.replace, path, f"{path}.{stamp}.corrupt")
            logging.error("%s is corrupt; trying backups.", path)
    elif not os.path.exists(_get_backup_file(path)):
        return []

    file_name = os.path.basename(path)
    for candidate in _backup_candidates(path, key):
        try:
            items = _retry_io(_read_json_list, candidate, key)
        except ValueError:
            continue
        _atomic_write_json(path, {key: items})
        logging.warning("%s restored from %s", path, candidate)
        _notices.append(f"{file_name} foi restaurado do backup {os.path.basename(candidate)}.")
        return items

    logging.error("No usable backup for %s", path)
    _notices.append(f"{file_name} está corrompido e nenhum backup pôde ser lido.")
    return []


def _save_list_safe(path, key, items, backup_prefix):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        try:
            _read_json_list(path, key)
            bak_tmp = _get_backup_file(path) + '.tmp'
            shutil.copy2(path, bak_tmp)
            os.replace(bak_tmp, _get_backup_file(path))
            _create_daily_backup(path, backup_prefix)
        except (json.JSONDecodeError, ValueError, OSError):
            pass
    _atomic_write_json(path, {key: items})


# ---- Apps CRUD ----

def _sanitize_apps(items):
    """Repair entries that would otherwise crash the UI. Returns (apps, changed)."""
    apps = []
    changed = False
    for item in items:
        if not isinstance(item, dict):
            changed = True
            continue
        app = dict(item)
        if not isinstance(app.get('id'), str) or not app['id']:
            app['id'] = str(uuid.uuid4())
        if not isinstance(app.get('name'), str) or not app['name'].strip():
            app['name'] = "App sem nome"
        for field in ('path', 'icon_path'):
            if not isinstance(app.get(field), str):
                app[field] = ""
        total = app.get('total_time_seconds')
        if isinstance(total, bool) or not isinstance(total, (int, float)):
            app['total_time_seconds'] = 0
        changed = changed or app != item
        apps.append(app)
    return apps, changed


def load_apps():
    with _storage_lock:
        apps, changed = _sanitize_apps(_load_list_safe(DATA_FILE, 'apps'))
        if changed:
            save_apps(apps)
        return apps


def save_apps(apps):
    with _storage_lock:
        _save_list_safe(DATA_FILE, 'apps', apps, 'apps')


def find_app_by_path(path):
    """Return the tracked app that uses this executable, or None."""
    target = normalize_path(path)
    if not target:
        return None
    return next((a for a in load_apps() if normalize_path(a['path']) == target), None)


def unused_path(apps, path):
    """Return path, or "" if a listed app uses it: both would count the same playtime."""
    target = normalize_path(path)
    return "" if any(target and normalize_path(a['path']) == target for a in apps) else path


def _load_removed():
    try:
        return _read_json_list(REMOVED_FILE, 'removed')
    except (OSError, ValueError):
        return []


def _previous_history(name):
    """Return (seconds, last played) of a game that was removed from the list."""
    key = name.strip().lower()
    totals = [a for a in _load_removed()
              if isinstance(a, dict) and str(a.get('name', '')).strip().lower() == key]
    sessions = [s for s in load_sessions() if s['name'].strip().lower() == key]
    # The sessions may lack time recovered from old logs, so the larger one wins
    seconds = max([sum(s.get('duration_seconds') or 0 for s in sessions)]
                  + [a.get('total_time_seconds') or 0 for a in totals])
    dates = [s.get('end') for s in sessions] + [a.get('last_played') for a in totals]
    return seconds, max((d for d in dates if d), default=None)


def add_app(name, path, icon_path):
    """Add a game. One that was removed before, with the same name, gets its time back."""
    with _storage_lock:
        existing = find_app_by_path(path)
        if existing is not None:
            return existing

        apps = load_apps()
        same_name = [a for a in apps if a['name'].strip().lower() == name.strip().lower()]
        unlinked = next((a for a in same_name if not a['path'].strip()), None)
        if unlinked is not None:
            unlinked['path'] = path
            unlinked['icon_path'] = icon_path or unlinked['icon_path']
            save_apps(apps)
            return unlinked

        seconds, last_played = (0, None) if same_name else _previous_history(name)
        new_app = {
            "id": str(uuid.uuid4()),
            "name": name,
            "path": path,
            "icon_path": icon_path,
            "total_time_seconds": seconds,
            "last_played": last_played
        }
        apps.append(new_app)
        save_apps(apps)
        return new_app


def remove_app(app_id):
    with _storage_lock:
        apps = load_apps()
        new_apps = [app for app in apps if app.get('id') != app_id]
        if len(new_apps) == len(apps):
            return False
        gone = [app for app in apps if app.get('id') == app_id]
        names = {a['name'].strip().lower() for a in gone}
        kept = [a for a in _load_removed()
                if isinstance(a, dict) and str(a.get('name', '')).strip().lower() not in names]
        _atomic_write_json(REMOVED_FILE, {"removed": kept + gone})
        save_apps(new_apps)
        return True


def update_app_path(app_id, path, icon_path=None):
    with _storage_lock:
        apps = load_apps()
        for app in apps:
            if app.get('id') == app_id:
                app['path'] = path
                if icon_path is not None:
                    app['icon_path'] = icon_path
                save_apps(apps)
                return True
        return False


def update_app_time(app_id, seconds_to_add, last_played=None):
    with _storage_lock:
        apps = load_apps()
        for app in apps:
            if app.get('id') == app_id:
                app['total_time_seconds'] += seconds_to_add
                if last_played is not None:
                    app['last_played'] = last_played
                break
        save_apps(apps)


def apply_time_deltas(deltas, last_played_map=None):
    """Apply batched time updates in a single atomic disk write."""
    if not deltas:
        return
    last_played_map = last_played_map or {}
    with _storage_lock:
        apps = load_apps()
        changed = False
        for app in apps:
            app_id = app.get('id')
            delta = deltas.get(app_id, 0)
            if delta > 0:
                app['total_time_seconds'] = app.get('total_time_seconds', 0) + delta
                lp = last_played_map.get(app_id)
                if lp and (not app.get('last_played') or lp > app['last_played']):
                    app['last_played'] = lp
                changed = True
        if changed:
            save_apps(apps)


def upsert_recovered_app(name, total_time_seconds, last_played=None, path="", icon_path=""):
    """Restore an app from log data. Updates existing app if matched by name."""
    with _storage_lock:
        apps = load_apps()
        target_lower = name.strip().lower()
        for app in apps:
            if app.get('name', '').strip().lower() == target_lower:
                if total_time_seconds > app.get('total_time_seconds', 0):
                    app['total_time_seconds'] = total_time_seconds
                if last_played and (not app.get('last_played') or last_played > app['last_played']):
                    app['last_played'] = last_played
                if not app.get('icon_path') and icon_path:
                    app['icon_path'] = icon_path
                if not app.get('path') and path:
                    app['path'] = unused_path(apps, path)
                save_apps(apps)
                return app, False

        new_app = {
            "id": str(uuid.uuid4()),
            "name": name,
            "path": unused_path(apps, path),
            "icon_path": icon_path,
            "total_time_seconds": total_time_seconds,
            "last_played": last_played
        }
        apps.append(new_app)
        save_apps(apps)
        return new_app, True


# ---- Sessions CRUD ----

def load_sessions():
    with _storage_lock:
        return [
            s for s in _load_list_safe(SESSIONS_FILE, 'sessions')
            if isinstance(s, dict) and isinstance(s.get('name'), str)
        ]


def merge_active_sessions(saved, active):
    """
    Combine saved sessions with the running ones. Running sessions are also
    checkpointed to disk, so the saved copy is dropped to avoid counting twice.
    """
    live = {(a["name"].lower(), a["start"]) for a in active}
    return [s for s in saved if (s["name"].lower(), s.get("start")) not in live] + list(active)


def save_sessions(sessions):
    with _storage_lock:
        _save_list_safe(SESSIONS_FILE, 'sessions', sessions, 'sessions')


def record_session(app_id, name, path, start_dt, end_dt, duration_seconds=None):
    """Append or merge a gameplay session (YYYY-MM-DD HH:MM:SS)."""
    if isinstance(start_dt, str):
        start_str = start_dt
        start_obj = datetime.strptime(start_str, '%Y-%m-%d %H:%M:%S')
    else:
        start_obj = start_dt
        start_str = start_obj.strftime('%Y-%m-%d %H:%M:%S')

    if isinstance(end_dt, str):
        end_str = end_dt
        end_obj = datetime.strptime(end_str, '%Y-%m-%d %H:%M:%S')
    else:
        end_obj = end_dt
        end_str = end_obj.strftime('%Y-%m-%d %H:%M:%S')

    if duration_seconds is None:
        duration_seconds = max(1, int((end_obj - start_obj).total_seconds()))
    if duration_seconds <= 0:
        return None

    session = {
        "id": str(uuid.uuid4()),
        "app_id": app_id,
        "name": name,
        "path": path or "",
        "start": start_str,
        "end": end_str,
        "duration_seconds": int(duration_seconds),
    }

    with _storage_lock:
        sessions = load_sessions()
        # Avoid exact duplicates
        for s in sessions:
            if s.get("name", "").lower() == name.lower() and s.get("start") == start_str:
                if int(duration_seconds) > s.get("duration_seconds", 0):
                    s["end"] = end_str
                    s["duration_seconds"] = int(duration_seconds)
                    if not s.get("path") and path:
                        s["path"] = path
                    save_sessions(sessions)
                return s
        sessions.append(session)
        save_sessions(sessions)
    return session


def upsert_sessions_bulk(new_sessions):
    """
    Bulk-insert sessions rebuilt from the log. A session that overlaps ones
    already saved for the same game never adds the same playtime twice.
    """
    if not new_sessions:
        return 0
    with _storage_lock:
        sessions = load_sessions()
        by_name = {}
        for s in sessions:
            by_name.setdefault(s["name"].strip().lower(), []).append(s)

        added = 0
        updated = False
        removed_ids = set()
        for ns in new_sessions:
            same_game = by_name.setdefault(ns["name"].strip().lower(), [])
            overlapping = [
                s for s in same_game
                if s.get("start") == ns["start"]
                or (s.get("start", "") < ns["end"] and s.get("end", "") > ns["start"])
            ]
            if not overlapping:
                entry = {
                    "id": ns.get("id") or str(uuid.uuid4()),
                    "app_id": ns.get("app_id", ""),
                    "name": ns["name"],
                    "path": ns.get("path", ""),
                    "start": ns["start"],
                    "end": ns["end"],
                    "duration_seconds": int(ns["duration_seconds"]),
                }
                sessions.append(entry)
                same_game.append(entry)
                added += 1
                continue

            cur = overlapping[0]
            if not cur.get("path") and ns.get("path"):
                cur["path"] = ns["path"]
                updated = True

            covered = sum(s.get("duration_seconds", 0) for s in overlapping)
            # Several short sessions may appear as one in the log (gaps are
            # bridged), so only replace them if real playtime is missing.
            tolerance = 60 if len(overlapping) > 1 else 0
            if ns["duration_seconds"] <= covered + tolerance:
                continue
            cur["start"] = min([ns["start"]] + [s.get("start", ns["start"]) for s in overlapping])
            cur["end"] = max([ns["end"]] + [s.get("end", ns["end"]) for s in overlapping])
            cur["duration_seconds"] = int(ns["duration_seconds"])
            for extra in overlapping[1:]:
                removed_ids.add(id(extra))
                same_game.remove(extra)
            updated = True

        if added > 0 or updated:
            sessions = [s for s in sessions if id(s) not in removed_ids]
            sessions.sort(key=lambda x: x.get("start", ""))
            save_sessions(sessions)
        return added


def split_session_by_day(session):
    """
    Split a session dict across midnight boundaries into per-day slices.
    Durations follow the tracked seconds, not the wall clock, so time the PC
    spent suspended is not shown as playtime.
    """
    try:
        start_dt = datetime.strptime(session["start"], '%Y-%m-%d %H:%M:%S')
        end_dt = datetime.strptime(session["end"], '%Y-%m-%d %H:%M:%S')
    except (KeyError, TypeError, ValueError):
        return []

    tracked = int(session.get("duration_seconds") or 0)
    if end_dt <= start_dt:
        end_dt = start_dt + timedelta(seconds=max(1, tracked))
    wall = int((end_dt - start_dt).total_seconds())
    total = min(tracked, wall) if tracked > 0 else wall

    slices = []
    cur = start_dt
    assigned = 0
    while cur < end_dt:
        next_midnight = datetime.combine(cur.date() + timedelta(days=1), datetime.min.time())
        stop = min(next_midnight, end_dt)
        # Cumulative rounding keeps the slices adding up exactly to the total
        cumulative = round(total * (stop - start_dt).total_seconds() / wall)
        at_midnight = stop == next_midnight
        slices.append({
            "date": cur.strftime('%Y-%m-%d'),
            "name": session["name"],
            "path": session.get("path", ""),
            "start_sec": cur.hour * 3600 + cur.minute * 60 + cur.second,
            "end_sec": 86400 if at_midnight else stop.hour * 3600 + stop.minute * 60 + stop.second,
            "start_str": cur.strftime('%H:%M:%S'),
            "end_str": "23:59:59" if at_midnight else stop.strftime('%H:%M:%S'),
            "duration_seconds": cumulative - assigned,
        })
        assigned = cumulative
        cur = stop
    return slices
