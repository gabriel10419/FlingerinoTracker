"""
Brings data left next to the program by versions up to 1.1.x into the per-user folder.

The original files are only read, never changed or removed. Each source folder is
remembered with the size and date of its files, so it is read again only if an old
version was used there in the meantime. What is already in the per-user folder is
kept: playtime is merged without counting the same session twice.
"""
import heapq
import json
import logging
import ntpath
import os
import shutil

from src.data import storage

_TRACKED_FILES = (
    os.path.join('data', 'apps.json'),
    os.path.join('data', 'sessions.json'),
    'tracker_debug.log',
)


def _state_file():
    return os.path.join(storage.DATA_DIR, 'migration.json')


def _load_state():
    try:
        with open(_state_file(), 'r', encoding='utf-8') as f:
            state = json.load(f)
        if isinstance(state.get('sources'), dict) and isinstance(state.get('imported'), dict):
            return state
    except (AttributeError, OSError, ValueError):
        pass
    return {"sources": {}, "imported": {}}


def _signature(folder):
    signature = {}
    for name in _TRACKED_FILES:
        for candidate in (name, name + '.bak'):
            try:
                info = os.stat(os.path.join(folder, candidate))
            except FileNotFoundError:
                continue
            signature[candidate] = [info.st_size, info.st_mtime_ns]
            break
    return signature


def _copy_file(source, target):
    """Copy through a temporary file, so an interrupted copy is never used."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    temporary = target + '.tmp'
    storage._retry_io(shutil.copy2, source, temporary)
    storage._retry_io(os.replace, temporary, target)


def _copy_missing(source_dir, target_dir, skip=()):
    for folder, _, files in os.walk(source_dir):
        for name in files:
            source = os.path.join(folder, name)
            target = os.path.join(target_dir, os.path.relpath(source, source_dir))
            if name in skip or name.endswith('.tmp') or os.path.exists(target):
                continue
            _copy_file(source, target)


def _has_local_data():
    return any(
        os.path.exists(path + suffix)
        for path in (storage.DATA_FILE, storage.SESSIONS_FILE) for suffix in ('', '.bak')
    )


def _read_old_list(folder, key):
    """Read a list, falling back to the old folder's own backups if it is corrupt."""
    data_dir = os.path.join(folder, 'data')
    path = os.path.join(data_dir, f'{key}.json')
    backups = os.path.join(data_dir, 'backups')
    candidates = [path, path + '.bak']
    if os.path.isdir(backups):
        candidates += [os.path.join(backups, f) for f in sorted(os.listdir(backups), reverse=True)
                       if f.startswith(f'{key}-') and f.endswith('.json')]
    unreadable = False
    for candidate in candidates:
        try:
            return storage._retry_io(storage._read_json_list, candidate, key)
        except FileNotFoundError:
            continue
        except ValueError:
            unreadable = True
    if unreadable:
        logging.error("No usable %s in %s", key, data_dir)
        storage._notices.append(f"{key}.json em {data_dir} está corrompido e não pôde ser lido.")
    return []


def _valid_session(session):
    return (
        isinstance(session, dict)
        and all(isinstance(session.get(k), str) and session[k] for k in ('name', 'start', 'end'))
        and isinstance(session.get('duration_seconds'), (int, float))
    )


def _seconds_by_game(sessions):
    totals = {}
    for s in sessions:
        key = storage._session_game(s)
        totals[key] = totals.get(key, 0) + (s.get('duration_seconds') or 0)
    return totals


def _find_same_app(app, local_apps):
    # Not by exe: one emulator may have been tracked under a different name per game
    name = app['name'].strip().lower()
    for same in (
        lambda a: a['id'] == app['id'],
        lambda a: app['id'] in a.get('former_ids', []),
        lambda a: a['name'].strip().lower() == name,
        lambda a: name in [n.strip().lower() for n in a.get('former_names', [])],
    ):
        found = next((a for a in local_apps if same(a)), None)
        if found is not None:
            return found
    return None


def _merge(folder, imported):
    """Add the old folder's games and playtime to the data already in use. Returns its games."""
    old_apps, _ = storage._sanitize_apps(_read_old_list(folder, 'apps'))
    old_sessions = [dict(s) for s in _read_old_list(folder, 'sessions') if _valid_session(s)]
    apps = storage.load_apps()
    sessions_before = storage.load_sessions()

    matches = [(app, _find_same_app(app, apps)) for app in old_apps]
    targets = {}
    for old, new in matches:
        targets.setdefault(old['name'].strip().lower(), new or old)
    for s in old_sessions:
        target = targets.get(s['name'].strip().lower())
        if target is not None:
            s['name'], s['app_id'] = target['name'], target['id']

    before = _seconds_by_game(sessions_before)
    old_seconds = _seconds_by_game(old_sessions)
    storage.upsert_sessions_bulk(old_sessions)
    returned = []
    try:
        after = _seconds_by_game(storage.load_sessions())
        for old, current in matches:
            total = old['total_time_seconds']
            if current is None:
                # It may be back after being removed here; its sessions come along
                removed = [a['id'] for a in storage._load_removed()
                           if a['name'].strip().lower() == old['name'].strip().lower()]
                old['former_ids'] = old.get('former_ids', []) + [i for i in removed if i != old['id']]
                old['total_time_seconds'] = max(
                    total, sum(after.get(i, 0) for i in {old['id'], *removed}))
                returned.extend(removed)
                old['path'] = storage.unused_path(apps, old['path'])
                apps.append(old)
                continue
            key = current['id']
            added = max(0, after.get(key, 0) - before.get(key, 0))
            before[key] = after.get(key, 0)  # do not add it again for a duplicate entry
            if old['id'] in imported:       # read before: only what was played since
                missing = total - imported[old['id']]
            elif old['id'] == current['id']:  # both are copies of the same data
                missing = total - current['total_time_seconds']
            else:                           # separate history, minus shared sessions
                missing = total - max(0, old_seconds.get(key, 0) - added)
            current['total_time_seconds'] += max(0, added, missing)
            if old.get('last_played') and old['last_played'] > (current.get('last_played') or ""):
                current['last_played'] = old['last_played']
            if not current['icon_path']:
                current['icon_path'] = old['icon_path']
        storage.save_apps(apps)
        for app_id in returned:
            storage._forget_removed(app_id)
    except OSError:
        storage.save_sessions(sessions_before)  # the next attempt starts from scratch
        raise
    return old_apps


def _log_lines(path):
    """Yield (timestamp, line). Lines without one belong to the entry above them."""
    stamp = ""
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        for line in f:
            if line[:2] == '20' and line[4:5] == '-' and line[19:20] == ',':
                stamp = line[:23]
            yield stamp, line if line.endswith('\n') else line + '\n'


def _merge_log(source):
    """Combine both logs in time order, because log recovery relies on it."""
    if not os.path.exists(source):
        return
    if not os.path.exists(storage.LOG_FILE):
        _copy_file(source, storage.LOG_FILE)
        return
    temporary = storage.LOG_FILE + '.tmp'
    with open(temporary, 'w', encoding='utf-8') as out:
        current, seen = None, set()
        for stamp, line in heapq.merge(_log_lines(storage.LOG_FILE), _log_lines(source),
                                       key=lambda item: item[0]):
            if stamp != current:
                current, seen = stamp, set()
            if line not in seen:
                seen.add(line)
                out.write(line)
    storage._retry_io(os.replace, temporary, storage.LOG_FILE)


def _relink_icons():
    """Icon paths are absolute; point them to the copies in the per-user folder."""
    apps = storage.load_apps()
    changed = False
    for app in apps:
        if not app['icon_path']:
            continue
        local = os.path.join(storage.CACHE_DIR, ntpath.basename(app['icon_path']))
        if local != app['icon_path'] and os.path.exists(local):
            app['icon_path'] = local
            changed = True
    if changed:
        storage.save_apps(apps)


def _migrate(folder):
    signature = _signature(folder)
    state = _load_state()
    source = storage.normalize_path(folder)
    if not signature or state['sources'].get(source) == signature:
        return False

    old_data = os.path.join(folder, 'data')
    _copy_missing(os.path.join(folder, 'cache'), storage.CACHE_DIR)
    _merge_log(os.path.join(folder, 'tracker_debug.log'))
    if _has_local_data():
        old_apps = _merge(folder, state['imported'])
        old_settings = os.path.join(old_data, 'settings.json')
        local_settings = os.path.join(storage.DATA_DIR, 'settings.json')
        if os.path.exists(old_settings) and not os.path.exists(local_settings):
            _copy_file(old_settings, local_settings)
    else:
        # apps.json goes last: an interrupted copy is then completed by a merge
        _copy_missing(old_data, storage.DATA_DIR, skip=('apps.json', 'migration.json'))
        if os.path.exists(os.path.join(old_data, 'apps.json')):
            _copy_file(os.path.join(old_data, 'apps.json'), storage.DATA_FILE)
        old_apps = storage.load_apps()
    _relink_icons()

    for app in old_apps:
        known = state['imported'].get(app['id'], 0)
        state['imported'][app['id']] = max(known, app['total_time_seconds'])
    state['sources'][source] = signature
    storage._atomic_write_json(_state_file(), state)
    return True


def migrate_old_data(folder=None):
    """
    Import data found next to the program. Call before logging is set up and only
    while holding the single-instance lock. Returns True if something was imported.
    """
    folder = folder or storage.get_app_path()
    if storage.normalize_path(folder) == storage.normalize_path(storage.BASE_PATH):
        return False
    try:
        with storage._storage_lock:
            imported = _migrate(folder)
    except Exception:
        # Never block the app. Nothing is recorded, so the next start tries again.
        logging.exception("Could not import data from %s", folder)
        storage._notices.append(
            f"Não foi possível copiar os dados de {folder}. "
            "Eles continuam lá e o programa tentará de novo na próxima abertura."
        )
        return False
    if imported:
        storage._notices.append(f"Seus dados foram copiados para {storage.BASE_PATH}.")
    return imported
