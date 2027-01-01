import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
import sys
from datetime import datetime, timedelta
from src.data.names import normalize_title, without_disc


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
EMULATORS_FILE = os.path.join(DATA_DIR, 'emulators.json')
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
        keys = app.get('game_keys', [])
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            app['game_keys'] = []
        for field in ('former_ids', 'former_names'):
            if not isinstance(app.get(field, []), list):
                app[field] = []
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
    """Return the tracked app that uses this executable, or None. Prefers the one being counted."""
    target = normalize_path(path)
    if not target:
        return None
    found = [a for a in load_apps() if normalize_path(a['path']) == target]
    return next((a for a in found if not a.get('paused')), found[0] if found else None)


def unused_path(apps, path):
    """Return path, or "" if a listed app or emulator uses it: both would count the same time."""
    target = normalize_path(path)
    used = {normalize_path(a['path']) for a in apps + load_emulators()}
    return "" if target and target in used else path


def _load_removed():
    """Games taken off the list, oldest first."""
    try:
        items = _read_json_list(REMOVED_FILE, 'removed')
    except (OSError, ValueError):
        return []
    return _sanitize_apps(items)[0]


def _save_removed(removed):
    _atomic_write_json(REMOVED_FILE, {"removed": removed})


def _forget_removed(app_id):
    removed = _load_removed()
    kept = [a for a in removed if a['id'] != app_id]
    if len(kept) != len(removed):
        _save_removed(kept)


def _name_key(name):
    return str(name or "").strip().lower()


def display_name(app):
    """Name plus the label that tells apart games with the same name."""
    label = str(app.get('label') or "").strip()
    return f"{app['name']} · {label}" if label else app['name']


def _new_app(name, path, icon_path):
    return {"id": str(uuid.uuid4()), "name": name, "path": path, "icon_path": icon_path,
            "total_time_seconds": 0, "last_played": None}


# ---- Items that share an exe or an emulator game: only one of them counts the time ----

def _share_source(a, b):
    def exe(app):
        return normalize_path(app['path'] or ("" if app.get('game_keys') else app.get('former_path')))

    return bool((exe(a) and exe(a) == exe(b)) or set(a.get('game_keys', [])) & set(b.get('game_keys', [])))


def _make_active(apps, app):
    app.pop('paused', None)
    for other in apps:
        if other is not app and _share_source(app, other):
            other['paused'] = True


def _ensure_active(apps):
    """When the item being counted is gone, another one with the same source takes its place."""
    for app in apps:
        if app.get('paused'):
            group = [app] + [a for a in apps if a is not app and _share_source(app, a)]
            if all(a.get('paused') for a in group):
                max(group, key=lambda a: a.get('last_played') or "").pop('paused')


def set_active(app_id):
    """Count the time in this item from now on."""
    with _storage_lock:
        apps = load_apps()
        app = next((a for a in apps if a['id'] == app_id), None)
        if app is not None:
            _make_active(apps, app)
            save_apps(apps)


def set_label(app_id, label):
    with _storage_lock:
        apps = load_apps()
        for app in apps:
            if app['id'] == app_id:
                app['label'] = label.strip()
                save_apps(apps)


def set_ignored(app_id, ignored):
    """Hide a game from the list and the calendar, or show it again. It is counted anyway."""
    with _storage_lock:
        apps = load_apps()
        for app in apps:
            if app['id'] == app_id:
                app['ignored'] = bool(ignored)
                save_apps(apps)


def start_separate(app_id, label):
    """Create another item for the same game, which counts the time from now on."""
    with _storage_lock:
        load_sessions()  # older sessions must already belong to the existing item
        apps = load_apps()
        source = next((a for a in apps if a['id'] == app_id), None)
        if source is None:
            return None
        app = _new_app(source['name'], source['path'], source['icon_path'])
        for field in ('emulator', 'emulator_kind', 'former_path'):
            if source.get(field):
                app[field] = source[field]
        app.update(game_keys=list(source.get('game_keys', [])), label=label.strip())
        apps.insert(apps.index(source) + 1, app)
        _make_active(apps, app)
        save_apps(apps)
        return app


# ---- Games that leave the list and come back ----

def _orphan_sessions(name):
    """Sessions of a game that only exists in the history."""
    known = {a['id'] for a in load_apps() + _load_removed()}
    return [s for s in load_sessions()
            if s.get('app_id') not in known and _name_key(s['name']) == _name_key(name)]


def _seconds(sessions):
    return sum(s.get('duration_seconds') or 0 for s in sessions)


def _returning_app(name, path, icon_path, old=None):
    """
    Return the entry for a game that is not listed: a new one, or the removed one with
    its counters. If the user chose to start from zero, the old hours stay aside in
    archived_seconds.
    """
    if old is None:
        old = next((a for a in reversed(_load_removed()) if _name_key(a['name']) == _name_key(name)), None)
    app = _new_app(name, path, icon_path)
    if old is None:
        sessions = _orphan_sessions(name)
    else:
        sessions = [s for s in load_sessions() if s.get('app_id') == old['id']]
        for field in ('id', 'total_time_seconds', 'last_played', 'archived_seconds', 'label',
                      'former_ids', 'former_names'):
            if old.get(field):
                app[field] = old[field]
    if not app.get('archived_seconds'):
        # The sessions may lack time recovered from old logs, so the larger one wins
        app['total_time_seconds'] = max(app['total_time_seconds'], _seconds(sessions))
    dates = [s.get('end') for s in sessions] + [app['last_played']]
    app['last_played'] = max((d for d in dates if d), default=None)
    return app


def add_app(name, path, icon_path):
    """Add a game. One that was removed before, with the same name, gets its time back."""
    with _storage_lock:
        existing = find_app_by_path(path)
        if existing is not None:
            return existing

        load_sessions()
        apps = load_apps()
        same_name = [a for a in apps if _name_key(a['name']) == _name_key(name)]
        unlinked = next((a for a in same_name if not a['path'].strip() and not a.get('emulator')), None)
        if unlinked is not None:
            unlinked['path'] = path
            unlinked['icon_path'] = icon_path or unlinked['icon_path']
            save_apps(apps)
            return unlinked

        new_app = _new_app(name, path, icon_path) if same_name else _returning_app(name, path, icon_path)
        apps.append(new_app)
        save_apps(apps)
        _forget_removed(new_app['id'])
        load_sessions()
        return new_app


def _start_from_zero(app):
    app['archived_seconds'] = (app.get('archived_seconds') or 0) + app['total_time_seconds']
    app['total_time_seconds'] = 0


def set_count_from_zero(app_id, from_zero):
    """Put the hours so far aside, or count them again. The sessions are not touched."""
    with _storage_lock:
        apps = load_apps()
        for app in apps:
            if app['id'] == app_id:
                if from_zero:
                    _start_from_zero(app)
                else:
                    app['total_time_seconds'] += app.pop('archived_seconds', None) or 0
                save_apps(apps)


def remove_app(app_id, restart_from_zero=False):
    """Take a game off the list. Its counters are kept for when it is added again."""
    with _storage_lock:
        apps = load_apps()
        new_apps = [app for app in apps if app.get('id') != app_id]
        if len(new_apps) == len(apps):
            return False
        gone = [app for app in apps if app.get('id') == app_id]
        if restart_from_zero:
            for app in gone:
                _start_from_zero(app)
        for app in gone:
            app.pop('paused', None)
        load_sessions()
        _save_removed([a for a in _load_removed() if a['id'] != app_id] + gone)
        _ensure_active(new_apps)
        save_apps(new_apps)
        return True


# ---- Emulators ----

def load_emulators():
    with _storage_lock:
        return [
            e for e in _load_list_safe(EMULATORS_FILE, 'emulators')
            if isinstance(e, dict) and all(isinstance(e.get(k), str) for k in ('id', 'name', 'kind', 'path'))
        ]


def add_emulator(name, kind, path, icon_path):
    """Add an emulator. A game that was tracked by this exe keeps its hours."""
    with _storage_lock:
        emulators = load_emulators()
        target = normalize_path(path)
        existing = next((e for e in emulators if normalize_path(e['path']) == target), None)
        if existing is not None:
            return existing
        emulator = {"id": str(uuid.uuid4()), "name": name, "kind": kind,
                    "path": path, "icon_path": icon_path}
        _save_list_safe(EMULATORS_FILE, 'emulators', emulators + [emulator], 'emulators')

        apps = load_apps()
        for app in apps:
            if normalize_path(app['path']) == target:
                app.update(path="", former_path=app['path'], emulator=name, emulator_kind=kind)
                save_apps(apps)
        return emulator


def remove_emulator(emulator_id):
    """Stop detecting its games; they stay listed with their hours."""
    with _storage_lock:
        emulators = load_emulators()
        gone = [e for e in emulators if e['id'] == emulator_id]
        _save_list_safe(EMULATORS_FILE, 'emulators',
                        [e for e in emulators if e['id'] != emulator_id], 'emulators')
        paths = {normalize_path(e['path']) for e in gone}
        apps = load_apps()
        for app in apps:
            # A game that was never detected goes back to being tracked by the exe
            if not app.get('game_keys') and normalize_path(app.get('former_path')) in paths:
                app['path'] = app.pop('former_path')
                app.pop('emulator', None)
                app.pop('emulator_kind', None)
                save_apps(apps)


def history_names():
    """Names that appear in the sessions or were removed from the list."""
    names = {}
    for name in [s['name'] for s in load_sessions()] + [a['name'] for a in _load_removed()]:
        names.setdefault(_name_key(name), name)
    return sorted(names.values(), key=str.lower)


def other_games(app_id):
    """
    Every other game, listed, removed or only in the history, as dicts with target (for
    join_app), name, title and seconds.
    """
    with _storage_lock:
        listed, removed = load_apps(), _load_removed()
        found = [{"target": a['id'], "name": a['name'],
                  "title": display_name(a) + (" (ignorado)" if a.get('ignored') else ""),
                  "seconds": a['total_time_seconds'] + (a.get('archived_seconds') or 0)}
                 for a in listed + removed if a['id'] != app_id]
        known = {a['id'] for a in listed + removed}
        history = {}
        for s in load_sessions():
            if s.get('app_id') not in known:
                entry = history.setdefault(_name_key(s['name']), {
                    "target": s['name'], "name": s['name'], "title": s['name'], "seconds": 0})
                entry["seconds"] += s.get('duration_seconds') or 0
        return sorted(found + list(history.values()), key=lambda g: g["title"].lower())


def game_titles():
    """Return {app_id: title} of the listed and the removed games."""
    with _storage_lock:
        return {a['id']: display_name(a) for a in _load_removed() + load_apps()}


def _similar_name(name, apps):
    """An older name that may be this same game, for the user to confirm."""
    def simple(text):
        return re.sub(r'[^a-z0-9]', '', text.lower())

    own = simple(name)
    listed = {_name_key(a['name']): a for a in apps}
    for other in [a['name'] for a in apps] + history_names():
        app = listed.get(_name_key(other))
        if app is not None and (app['path'].strip() or app.get('game_keys')):
            continue  # a PC game, or another game that was already identified
        text = simple(other)
        if min(len(own), len(text)) >= 4 and own != text and (own in text or text in own):
            return other
    return None


def find_or_create_game(emulator, key, name, install_dir="", ignore=False):
    """
    Return (app, created) for a game detected in an emulator, or in Steam, which is
    handled as one. key is None when the game could not be identified; then a new entry
    is always created. install_dir finds a game that was added by its exe. ignore creates
    the entry as an ignored one.
    """
    with _storage_lock:
        apps = load_apps()
        full_key = f"{emulator['kind']}:{key}" if key else None
        keys = [full_key] if full_key else []
        link = {"emulator": emulator['name'], "emulator_kind": emulator['kind']}
        load_sessions()
        if full_key:
            known = [a for a in apps if full_key in a.get('game_keys', [])]
            if known:
                return next((a for a in known if not a.get('paused')), known[0]), False
            folder = normalize_path(install_dir)
            inside = [a for a in apps if folder and normalize_path(a['path']).startswith(folder + os.sep)]
            if inside:
                for app in inside:
                    if app is inside[0] or _share_source(app, inside[0]):
                        app['game_keys'] = app.get('game_keys', []) + [full_key]
                save_apps(apps)
                return next((a for a in inside if not a.get('paused')), inside[0]), False
            # It may have been renamed by the user before being removed
            removed = next((a for a in reversed(_load_removed())
                            if full_key in a.get('game_keys', [])), None)
            if removed is not None:
                app = _returning_app(removed['name'], "", emulator.get('icon_path') or "", removed)
                app.update(link, game_keys=removed['game_keys'])
                return _add_game(apps, app), True

        def same_name():
            found = [a for a in apps if _name_key(a['name']) == _name_key(name)]
            return next((a for a in found if not a.get('paused')), found[0] if found else None)

        listed = same_name()
        if listed is not None and (listed['path'].strip() or not full_key
                                   or listed.get('emulator_kind', emulator['kind']) != emulator['kind']):
            name = f"{name} ({emulator['name']})"  # another game, or the PC version
            listed = same_name()
        if listed is None and full_key:
            # Another disc or version of a game that the user has renamed
            listed = next((a for a in apps if a.get('emulator_kind') == emulator['kind'] and not a.get('paused')
                           and _name_key(name) in map(_name_key, a.get('former_names', []))), None)
        if listed is not None and full_key:
            for app in [listed] + [a for a in apps if a is not listed and _share_source(a, listed)]:
                app.setdefault('game_keys', []).append(full_key)
            listed.update(link)
            save_apps(apps)
            return listed, False

        app = _returning_app(name, "", emulator.get('icon_path') or "")
        app.update(link, game_keys=keys)
        if ignore:
            app['ignored'] = True
        elif full_key and not app['last_played']:
            app['maybe_same_as'] = _similar_name(name, apps)
        return _add_game(apps, app), True


def _add_game(apps, app):
    apps.append(app)
    save_apps(apps)
    _forget_removed(app['id'])
    load_sessions()
    return app


def dismiss_suggestion(app_id):
    with _storage_lock:
        apps = load_apps()
        for app in apps:
            if app['id'] == app_id and app.pop('maybe_same_as', None):
                save_apps(apps)


def _remember_names(app, *names):
    """Older logs only have names, so keep the ones this game had."""
    known = app.get('former_names', [])
    keys = {_name_key(n) for n in known + [app['name']]}
    for name in names:
        if _name_key(name) not in keys:
            keys.add(_name_key(name))
            known = known + [name]
    if known:
        app['former_names'] = known


def _adopt_orphans(name):
    """Give an id to a game that only exists in the history. Returns its entry or None."""
    sessions = _orphan_sessions(name)
    if not sessions:
        return None
    game = _new_app(sessions[0]['name'], "", "")
    game['total_time_seconds'] = _seconds(sessions)
    game['last_played'] = max((s.get('end') or "" for s in sessions)) or None
    _save_removed(_load_removed() + [game])
    load_sessions()
    return game


def _save_with_sessions(apps, app, ids):
    """Save the apps and hand the sessions of these ids over to app."""
    sessions = load_sessions()
    before = [dict(s) for s in sessions]
    for s in sessions:
        if s.get('app_id') in ids:
            s['name'], s['app_id'] = app['name'], app['id']
    if sessions != before:
        save_sessions(sessions)
    try:
        save_apps(apps)
    except OSError:
        save_sessions(before)
        raise


def rename_app(app_id, new_name):
    """Rename a game together with its sessions. Another game may have the same name."""
    with _storage_lock:
        new_name = new_name.strip()
        load_sessions()
        apps = load_apps()
        app = next((a for a in apps if a['id'] == app_id), None)
        if app is None or not new_name:
            return None
        _adopt_orphans(new_name)  # otherwise their sessions would go to this game
        old_name, app['name'] = app['name'], new_name
        _remember_names(app, old_name)
        app.pop('maybe_same_as', None)
        _save_with_sessions(apps, app, {app_id})
        return app


def join_app(app_id, target):
    """
    Make this and another game a single one, with the name of the other and the hours of
    both. target is an id, or the name of a game. Returns the resulting app or None.
    """
    with _storage_lock:
        load_sessions()
        apps = load_apps()
        app = next((a for a in apps if a['id'] == app_id), None)
        if app is None:
            return None
        listed = [a for a in apps if a is not app]
        removed = [a for a in reversed(_load_removed())]

        def find(items):
            return (next((a for a in items if a['id'] == target), None)
                    or next((a for a in items if _name_key(a['name']) == _name_key(target)), None))

        result = find(listed)
        if result is not None:
            other = app
            apps.remove(app)
            result['path'] = result['path'] or app['path']
        else:
            result, other = app, find(removed) or _adopt_orphans(target)
            if other is None:
                return None
            old_name, result['name'] = result['name'], other['name']
            _remember_names(result, old_name)
            if other.get('label'):
                result['label'] = other['label']

        active = not result.get('paused') or not app.get('paused')
        for field in ('game_keys', 'former_ids'):
            values = result.get(field, [])
            result[field] = values + [v for v in other.get(field, []) if v not in values]
        result['former_ids'].append(other['id'])
        _remember_names(result, other['name'], *other.get('former_names', []))
        for field in ('emulator', 'emulator_kind'):
            if other.get(field):
                result.setdefault(field, other[field])
        result['icon_path'] = result['icon_path'] or other['icon_path']
        result['total_time_seconds'] += other['total_time_seconds']
        archived = (result.get('archived_seconds') or 0) + (other.get('archived_seconds') or 0)
        if archived:
            result['archived_seconds'] = archived
        result['last_played'] = max(result.get('last_played') or "", other.get('last_played') or "") or None
        result.pop('maybe_same_as', None)
        if active:
            _make_active(apps, result)
        _ensure_active(apps)
        if not app.get('ignored'):
            result.pop('ignored', None)  # a visible game does not disappear when it is joined
        _save_with_sessions(apps, result, {result['id'], other['id']})
        _forget_removed(other['id'])
        return result


def unify_discs():
    """Up to 1.3.0 each disc of a game became a separate game. Make them one."""
    def split(key):
        kind, mark, title = key.partition(':title:')
        return (kind + mark, title) if mark else ("", key)

    with _storage_lock:
        apps = load_apps()
        named_by_title = {}  # id of each game with a disc in its key -> still has the detected name
        for app in apps:
            old = app.get('game_keys', [])
            new = [p + normalize_title(without_disc(t)) if p else t for p, t in map(split, old)]
            if new != old:
                app['game_keys'] = list(dict.fromkeys(new))
                named_by_title[app['id']] = normalize_title(app['name']) in [split(k)[1] for k in old]
        if not named_by_title:
            return
        save_apps(apps)
        for app in apps:
            if named_by_title.get(app['id']):
                rename_app(app['id'], without_disc(app['name']))

        for app_id in reversed(list(named_by_title)):
            apps = load_apps()
            app = next((a for a in apps if a['id'] == app_id), None)
            other = app and next((a for a in apps if a is not app and _share_source(a, app)), None)
            if not other:
                continue
            if named_by_title[app_id]:
                join_app(app_id, other['id'])
            elif named_by_title.get(other['id']):
                join_app(other['id'], app_id)
            else:  # the user named both, so keep both
                _make_active(apps, max(app, other, key=lambda a: a.get('last_played') or ""))
                save_apps(apps)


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


def find_logged_games(app_id, name):
    """
    Games that an entry of the log may belong to, most likely first. Logs written before
    1.4.0 have no id, and may have a name that the game does not use anymore.
    """
    games = load_apps() + _load_removed()
    if app_id:
        found = [a for a in games if a['id'] == app_id] or [
            a for a in games if app_id in a.get('former_ids', [])]
        if found:
            return found[:1]
    key = _name_key(name)
    return [a for a in games if key in map(_name_key, [a['name']] + a.get('former_names', []))]


def upsert_recovered_app(name, total_time_seconds, last_played=None, path="", icon_path="", app_id=""):
    """Restore an app from log data. Updates the existing app if there is one."""
    with _storage_lock:
        load_sessions()
        apps = load_apps()
        found = find_logged_games(app_id, name)
        app = next((a for a in apps if found and a['id'] == found[0]['id']), None)
        created = app is None
        if created:
            app = _returning_app(name, "", "", found[0] if found else None)
            for field in ('emulator', 'emulator_kind', 'game_keys', 'former_path'):
                if found and found[0].get(field):
                    app[field] = found[0][field]
            apps.append(app)
        counted = app['total_time_seconds'] + (app.get('archived_seconds') or 0)
        app['total_time_seconds'] += max(0, total_time_seconds - counted)
        if last_played and (not app.get('last_played') or last_played > app['last_played']):
            app['last_played'] = last_played
        app['icon_path'] = app['icon_path'] or icon_path
        if not app['path'] and path.lower().endswith('.exe') and not app.get('emulator'):
            app['path'] = unused_path(apps, path)
        save_apps(apps)
        _forget_removed(app['id'])
        load_sessions()
        return app, created


# ---- Sessions CRUD ----

def _link_sessions(sessions):
    """
    Each session belongs to the game with its app_id. Older ones may have no id, or one
    that does not exist anymore; they go to the game with their name. Returns True if
    something changed.
    """
    listed, removed = load_apps(), _load_removed()
    known = {a['id'] for a in listed + removed}
    joined, by_name = {}, {}
    for app in listed + removed[::-1]:
        by_name.setdefault(_name_key(app['name']), app)
        for former in app.get('former_ids', []):
            joined.setdefault(former, app)
    changed = False
    for s in sessions:
        if s.get('app_id') in known:
            continue
        app = joined.get(s.get('app_id')) or by_name.get(_name_key(s['name']))
        if app is not None:
            s['app_id'], s['name'] = app['id'], app['name']
            changed = True
    return changed


def load_sessions():
    with _storage_lock:
        sessions = [
            s for s in _load_list_safe(SESSIONS_FILE, 'sessions')
            if isinstance(s, dict) and isinstance(s.get('name'), str)
        ]
        if _link_sessions(sessions):
            try:
                save_sessions(sessions)
            except OSError:
                logging.warning("Could not save the links between sessions and games; will retry")
        return sessions


def _session_game(session):
    return session.get('app_id') or _name_key(session['name'])


def merge_active_sessions(saved, active):
    """
    Combine saved sessions with the running ones. Running sessions are also
    checkpointed to disk, so the saved copy is dropped to avoid counting twice.
    """
    live = {(_session_game(a), a["start"]) for a in active}
    return [s for s in saved if (_session_game(s), s.get("start")) not in live] + list(active)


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
            if _session_game(s) == _session_game(session) and s.get("start") == start_str:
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
        by_game = {}
        by_start = {}
        for s in sessions:
            by_game.setdefault(_session_game(s), []).append(s)
            by_start.setdefault(s.get("start"), []).append(s)

        def overlaps(game, ns):
            return [
                s for s in by_game.get(game, [])
                if s.get("start") == ns["start"]
                or (s.get("start", "") < ns["end"] and s.get("end", "") > ns["start"])
            ]

        candidates = {}
        added = 0
        updated = False
        removed_ids = set()
        for ns in new_sessions:
            logged = (ns.get("app_id") or "", _name_key(ns["name"]))
            if logged not in candidates:
                candidates[logged] = find_logged_games(*logged)
            ns = dict(ns)
            games = candidates[logged]
            if games:
                # Of several games with this name, the one that was running at that time
                game = next((g for g in games if overlaps(g['id'], ns)), games[0])
                ns["app_id"], ns["name"] = game['id'], game['name']
            elif ns.get("path"):
                # A game that was renamed before 1.4.0, which did not keep the old name
                same = [s for s in by_start.get(ns["start"], [])
                        if normalize_path(s.get("path")) == normalize_path(ns["path"])]
                if len(same) == 1:
                    ns["app_id"], ns["name"] = same[0].get("app_id", ""), same[0]["name"]
            overlapping = overlaps(_session_game(ns), ns)
            same_game = by_game.setdefault(_session_game(ns), [])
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
            "app_id": session.get("app_id") or "",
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
