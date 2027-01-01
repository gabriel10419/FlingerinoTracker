import psutil
import time
import os
import logging
import threading
from datetime import datetime
from PyQt5.QtCore import QThread, pyqtSignal
from src.data.storage import (
    CACHE_DIR, LOG_FILE, load_apps, apply_time_deltas, display_name, find_or_create_game, join_app,
    load_emulators, normalize_path, record_session, rename_app
)
from src.core import steam
from src.core.emulators import NO_GAME, UNKNOWN, EmulatorWatcher, Game, window_titles
from src.core.discord_rpc import DiscordRPCWorker, load_settings
from src.core.log_recovery import format_session_log

FLUSH_INTERVAL_SECONDS = 15
# A longer pause between ticks means the PC was suspended (or the clock changed)
MAX_TICK_GAP_SECONDS = 10
# Running sessions are written to the log this often, for "Recuperar do Log"
LOG_CHECKPOINT_SECONDS = 300
STEAM_SCAN_SECONDS = 5


class SteamGame:
    """A running Steam app. Has the same fields as EmulatorWatcher."""
    kind = 'steam'

    def __init__(self, app):
        self.app = app  # SteamApp, or None if Steam does not know it
        self.current = Game(steam.game_key(app.app_id), app.name) if app else UNKNOWN
        self.app_id = None


def setup_logging():
    """Log to the user data folder, even if something was already logged before."""
    root = logging.getLogger()
    if any(isinstance(h, logging.FileHandler) for h in root.handlers):
        return
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    handler = logging.FileHandler(LOG_FILE, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
    root.addHandler(handler)
    root.setLevel(logging.INFO)


def _exe_name(path):
    return os.path.basename(normalize_path(path))


def find_running_app_ids(apps, processes):
    """
    Match processes to tracked apps. An exact path wins. The file name alone is
    accepted (some games change folder on every update) only when a single
    tracked app has that name, so two different 'game.exe' never share time.
    """
    by_path = {}
    by_name = {}
    for app in apps:
        path = normalize_path(app.get('path'))
        if path and not app.get('paused'):
            by_path.setdefault(path, set()).add(app['id'])
            by_name.setdefault(os.path.basename(path), set()).add(app['id'])

    active = set()
    for proc in processes:
        exact = by_path.get(normalize_path(proc['exe']))
        if exact:
            active |= exact
            continue
        same_name = by_name.get((proc['name'] or _exe_name(proc['exe'])).lower(), set())
        if len(same_name) == 1:
            active |= same_name
    return active


def find_emulator_processes(emulators, processes):
    """Return [(emulator, process)], matching like find_running_app_ids."""
    found = []
    for proc in processes:
        ids = find_running_app_ids(emulators, [proc])
        found += [(e, proc) for e in emulators if e['id'] in ids]
    return found


class TrackerThread(QThread):
    time_updated = pyqtSignal(str, int)
    session_updated = pyqtSignal()
    game_detected = pyqtSignal(str, bool)  # (name, is a new entry)

    def __init__(self, flush_interval=FLUSH_INTERVAL_SECONDS):
        super().__init__()
        setup_logging()
        self._stop_event = threading.Event()
        self.flush_interval = flush_interval
        self._lock = threading.Lock()
        # Held while time is credited or saved, so a rename never splits a session
        self._io_lock = threading.RLock()
        self.emulators = []
        self._watchers = {}            # (pid, start time) -> (emulator_id, EmulatorWatcher)
        self.steam_enabled = False
        self._steam_open = False
        self._steam_games = {}         # Steam id -> SteamGame
        self._steam_scan = None        # (time, RunningAppID) of the last complete reading
        self._pending_deltas = {}      # app_id -> seconds not yet flushed
        self._pending_last_played = {} # app_id -> last timestamp str
        self._display_totals = {}      # app_id -> current total incl. pending
        self._active_sessions = {}     # app_id -> dict {app_id, name, path, start_dt, end_dt, duration}
        self._unsaved_sessions = []    # closed sessions whose write failed
        self._last_flush = time.monotonic()
        self._last_tick = None         # (monotonic, datetime) of the previous tick
        self._carry = 0.0              # fraction of a second not yet credited
        self._reload_apps_flag = True
        self.apps = []
        settings = load_settings()
        self.discord_rpc = DiscordRPCWorker(
            client_id=settings.get("discord_client_id", ""),
            enabled=settings.get("discord_rpc_enabled", False),
            default_image=settings.get("discord_default_image", ""),
        )
        logging.info("TrackerThread initialized.")

    def configure_discord(self, client_id, enabled, default_image=""):
        self.discord_rpc.configure(client_id, enabled, default_image)

    def reload_apps(self):
        """Force reloading apps.json on the next tick (e.g., after add/remove/recover)."""
        with self._lock:
            self._reload_apps_flag = True

    def get_active_sessions_snapshot(self):
        """Return currently running (in-memory) sessions for live calendar display."""
        with self._lock:
            return [
                {
                    "app_id": s["app_id"],
                    "name": s["name"],
                    "path": s["path"],
                    "start": s["start_dt"].strftime('%Y-%m-%d %H:%M:%S'),
                    "end": s["end_dt"].strftime('%Y-%m-%d %H:%M:%S'),
                    "duration_seconds": s["duration"],
                }
                for s in self._active_sessions.values()
            ]

    def get_emulator_status(self):
        """Return {emulator_id: (titles, current game name or state)} for open emulators."""
        with self._lock:
            names = self._titles()
            return {
                emulator_id: (list(w.titles), self._game_title(w, names))
                for emulator_id, w in self._watchers.values()
            }

    @staticmethod
    def _game_title(game, names):
        if not isinstance(game.current, Game):
            return names.get(game.app_id, game.current)
        return names.get(game.app_id, game.current.name)

    def _titles(self):
        return {a['id']: display_name(a) + (" (ignorado)" if a.get('ignored') else "") for a in self.apps}

    def get_steam_status(self):
        """Return None while Steam is closed or not being watched, or the names of its open games."""
        with self._lock:
            if not self._steam_open:
                return None
            names = self._titles()
            return [self._game_title(g, names) for g in self._steam_games.values() if g.app]

    def rename_game(self, app_id, new_name):
        """Rename a game, including the session that is running now."""
        return self._change_game(rename_app, app_id, new_name)

    def join_game(self, app_id, target):
        """Make two games one, even while one of them is running. See storage.join_app."""
        return self._change_game(join_app, app_id, target)

    def _change_game(self, change, app_id, value):
        with self._io_lock:
            self._flush_pending(persist_active_sessions=True)
            result = change(app_id, value)
            if result is None:
                return None
            new_id = result['id']
            with self._lock:
                session = self._active_sessions.pop(app_id, None)
                if session is not None:
                    session.update(app_id=new_id, name=result['name'])
                    self._active_sessions.setdefault(new_id, session)
                elif new_id in self._active_sessions:
                    self._active_sessions[new_id]["name"] = result['name']
                for _, watcher in self._watchers.values():
                    if watcher.app_id == app_id:
                        watcher.app_id = new_id
                self._reload_apps_flag = True
            self._reload_if_needed()
            return result

    def _flush_pending(self, persist_active_sessions=False):
        with self._io_lock:
            self._flush_pending_locked(persist_active_sessions)

    def _flush_pending_locked(self, persist_active_sessions):
        with self._lock:
            deltas = dict(self._pending_deltas)
            last_played = dict(self._pending_last_played)
            self._pending_deltas.clear()
            self._pending_last_played.clear()
            to_save = self._unsaved_sessions
            self._unsaved_sessions = []
            active = (
                [dict(s) for s in self._active_sessions.values() if s["duration"] > 0]
                if persist_active_sessions else []
            )
            self._last_flush = time.monotonic()

        try:
            apply_time_deltas(deltas, last_played)
        except Exception:
            # Keep the seconds in memory so the next flush can save them
            with self._lock:
                for app_id, secs in deltas.items():
                    self._pending_deltas[app_id] = self._pending_deltas.get(app_id, 0) + secs
                for app_id, stamp in last_played.items():
                    self._pending_last_played.setdefault(app_id, stamp)
                self._unsaved_sessions = to_save + self._unsaved_sessions
            raise

        while to_save:
            try:
                self._record(to_save[0])
            except Exception:
                with self._lock:
                    self._unsaved_sessions = to_save + self._unsaved_sessions
                raise
            to_save.pop(0)

        for s in active:
            self._record(s)

    @staticmethod
    def _record(s):
        record_session(
            app_id=s["app_id"],
            name=s["name"],
            path=s["path"],
            start_dt=s["start_dt"],
            end_dt=s["end_dt"],
            duration_seconds=s["duration"],
        )

    @staticmethod
    def _log_session(s):
        logging.info(format_session_log(
            s["name"], s["path"], s["start_dt"], s["end_dt"], s["duration"], s["app_id"]
        ))

    def _close_session(self, app_id):
        with self._lock:
            s = self._active_sessions.pop(app_id, None)
        if not s or s["duration"] <= 0:
            return
        self._log_session(s)
        try:
            self._record(s)
        except Exception:
            logging.exception("Could not save session; will retry on next flush")
            with self._lock:
                self._unsaved_sessions.append(s)
        self.session_updated.emit()

    def flush_now(self):
        """Flush buffered time deltas and active sessions immediately."""
        self._flush_pending(persist_active_sessions=True)

    def _reload_if_needed(self):
        with self._lock:
            if not self._reload_apps_flag:
                return
            self._reload_apps_flag = False
        try:
            loaded = load_apps()
            emulators = load_emulators()
            steam_enabled = bool(load_settings().get("steam_enabled"))
        except Exception:
            self.reload_apps()  # try again on the next tick
            raise
        with self._lock:
            self.apps = loaded
            self.emulators = emulators
            self.steam_enabled = steam_enabled
            valid_ids = {a['id'] for a in loaded}
            counting = {a['id'] for a in loaded if not a.get('paused')}
            for game in [w for _, w in self._watchers.values()] + list(self._steam_games.values()):
                if game.app_id is None or game.app_id in counting or not isinstance(game.current, Game):
                    continue
                # The user may have chosen another item to count the running game
                key = f"{game.kind}:{game.current.key}"
                game.app_id = next((a['id'] for a in loaded if a['id'] in counting
                                    and key in a.get('game_keys', [])), game.app_id)
            # Keep cached totals in sync with disk + any pending buffered seconds
            self._display_totals = {
                a['id']: a['total_time_seconds'] + self._pending_deltas.get(a['id'], 0)
                for a in loaded
            }
            removed_active = [aid for aid in self._active_sessions if aid not in valid_ids]
        for aid in removed_active:
            self._close_session(aid)

    def _advance_clock(self, now_mono, now_dt):
        """
        Return the whole seconds elapsed since the previous tick. After a
        suspend or a clock change, running sessions are closed and 0 is returned.
        """
        previous = self._last_tick
        self._last_tick = (now_mono, now_dt)
        if previous is None:
            return 0
        elapsed = now_mono - previous[0]
        wall = (now_dt - previous[1]).total_seconds()
        if elapsed > MAX_TICK_GAP_SECONDS or abs(wall - elapsed) > MAX_TICK_GAP_SECONDS:
            logging.info("Gap of %.0fs between ticks; closing sessions.", max(elapsed, wall))
            self._carry = 0.0
            for aid in list(self._active_sessions):
                self._close_session(aid)
            return 0
        self._carry += elapsed
        whole = int(self._carry)
        self._carry -= whole
        return whole

    @staticmethod
    def _list_processes():
        processes = []
        for p in psutil.process_iter(['name', 'exe', 'create_time']):
            try:
                processes.append({'name': p.info['name'] or "", 'exe': p.info['exe'] or "",
                                  'pid': p.pid, 'started': p.info['create_time']})
            except psutil.Error:
                continue
        return processes

    def _watch_emulators(self, processes, elapsed, now_dt):
        """
        Return ({app_id of a running game: (since, seconds) not yet credited}, emulator paths
        by app_id, the processes that are not emulators).
        """
        found = find_emulator_processes(self.emulators, processes) if self.emulators else []
        open_keys = {(p['pid'], p['started']) for _, p in found}
        with self._lock:
            self._watchers = {k: v for k, v in self._watchers.items() if k in open_keys}
        if not found:
            return {}, {}, processes

        titles = window_titles({p['pid'] for _, p in found})
        running, paths = {}, {}
        for emulator, proc in found:
            key = (proc['pid'], proc['started'])
            if key not in self._watchers:
                with self._lock:
                    self._watchers[key] = (emulator['id'], EmulatorWatcher(emulator['kind'], proc['pid']))
            watcher = self._watchers[key][1]
            changed = watcher.update(titles.get(proc['pid'], []), elapsed, now_dt)
            if watcher.current == NO_GAME:
                continue
            if watcher.app_id is None:
                if watcher.current == UNKNOWN:
                    started = changed[0] if changed else now_dt
                    app, created = find_or_create_game(
                        emulator, None, f"Jogo desconhecido {started:%d/%m/%Y %H:%M:%S}")
                else:
                    app, created = find_or_create_game(emulator, *watcher.current)
                self._identified(watcher, app, created)
            running[watcher.app_id] = changed or (now_dt, 0)
            paths[watcher.app_id] = emulator['path']
        used = {id(p) for _, p in found}
        return running, paths, [p for p in processes if id(p) not in used]

    def _identified(self, game, app, created):
        """Link a running game to its entry."""
        game.app_id = app['id']
        self.reload_apps()
        self._reload_if_needed()
        self.game_detected.emit(display_name(app), created and not app.get('ignored'))

    def _running_steam_ids(self):
        now = time.monotonic()
        current = steam.current_app_id()
        if self._steam_scan is None or self._steam_scan[1] != current or (
                now - self._steam_scan[0] >= STEAM_SCAN_SECONDS):
            self._steam_scan = (now, current, steam.running_app_ids())
        return self._steam_scan[2]

    def _watch_steam(self, processes, emulator_processes, now_dt):
        """Like _watch_emulators, for the games that Steam says are running."""
        self._steam_open = self.steam_enabled and any(
            p['name'].lower() == 'steam.exe' for p in processes)
        ids = self._running_steam_ids() if self._steam_open else set()
        with self._lock:
            self._steam_games = {i: g for i, g in self._steam_games.items() if i in ids}
        running, paths = {}, {}
        for steam_id in sorted(ids):
            if steam_id not in self._steam_games:
                app = steam.find_app(steam_id)
                logging.info("Steam app %s: %s", steam_id, app)
                with self._lock:
                    self._steam_games[steam_id] = SteamGame(app)
            game = self._steam_games[steam_id]
            if game.app is None:
                continue
            folder = normalize_path(game.app.install_dir)
            if folder:
                def inside(items):
                    return [p for p in items if normalize_path(p['exe']).startswith(folder + os.sep)]
                # Already counted: an emulator opened by Steam, or a game added by its exe
                if inside(emulator_processes) or find_running_app_ids(self.apps, inside(processes)):
                    continue
            if game.app_id is None:
                icon = os.path.join(CACHE_DIR, f"steam-{steam_id}.png")
                if not os.path.exists(icon) and not steam.save_icon(game.app, icon):
                    icon = ""
                app, created = find_or_create_game(
                    {"name": "Steam", "kind": "steam", "icon_path": icon}, *game.current,
                    install_dir=game.app.install_dir, ignore=not game.app.is_game)
                self._identified(game, app, created)
            running[game.app_id] = (now_dt, 0)
            paths[game.app_id] = f"steam://rungameid/{steam_id}"
        return running, paths

    def _tick(self, now_mono, now_dt):
        processes = self._list_processes()
        with self._io_lock:
            self._tick_locked(processes, now_mono, now_dt)

    def _tick_locked(self, processes, now_mono, now_dt):
        self._reload_if_needed()
        elapsed = self._advance_clock(now_mono, now_dt)
        now_str = now_dt.strftime('%Y-%m-%d %H:%M:%S')

        every_process = processes
        games, game_paths, processes = self._watch_emulators(processes, elapsed, now_dt)
        others = {id(p) for p in processes}
        steam_games, steam_paths = self._watch_steam(
            processes, [p for p in every_process if id(p) not in others], now_dt)
        games.update(steam_games)
        game_paths.update(steam_paths)
        with self._lock:
            apps_snapshot = list(self.apps)
        active_now_ids = find_running_app_ids(apps_snapshot, processes) | set(games)

        for app in apps_snapshot:
            app_id = app['id']
            if app_id not in active_now_ids:
                continue
            checkpoint = None
            with self._lock:
                sess = self._active_sessions.get(app_id)
                if sess is None:
                    # Time is credited from here on, so duration matches start/end.
                    # A game in an emulator also gets the time it took to recognize it.
                    since, waited = games.get(app_id, (now_dt, 0))
                    self._active_sessions[app_id] = {
                        "app_id": app_id,
                        "name": app['name'],
                        "path": app['path'].strip() or game_paths.get(app_id, ""),
                        "start_dt": since,
                        "end_dt": now_dt,
                        "duration": waited,
                        "logged": 0,
                    }
                    if waited:
                        self._pending_deltas[app_id] = self._pending_deltas.get(app_id, 0) + waited
                        self._pending_last_played[app_id] = now_str
                        self._display_totals[app_id] = self._display_totals.get(
                            app_id, app['total_time_seconds']) + waited
                    continue
                if elapsed <= 0:
                    continue
                sess["end_dt"] = now_dt
                sess["duration"] += elapsed
                self._pending_deltas[app_id] = self._pending_deltas.get(app_id, 0) + elapsed
                self._pending_last_played[app_id] = now_str
                new_total = self._display_totals.get(app_id, app['total_time_seconds']) + elapsed
                self._display_totals[app_id] = new_total
                if sess["duration"] - sess["logged"] >= LOG_CHECKPOINT_SECONDS:
                    sess["logged"] = sess["duration"]
                    checkpoint = dict(sess)
            if checkpoint:
                self._log_session(checkpoint)
            # Update UI immediately every second
            self.time_updated.emit(app_id, int(new_total))

        # Close sessions for apps that stopped running
        with self._lock:
            ended_ids = [aid for aid in self._active_sessions if aid not in active_now_ids]
        for aid in ended_ids:
            self._close_session(aid)

        self._update_discord(apps_snapshot, active_now_ids)

        # Flush buffered writes periodically (reduces SSD writes while keeping data safe)
        if (time.monotonic() - self._last_flush) >= self.flush_interval:
            self._flush_pending(persist_active_sessions=True)

    def _update_discord(self, apps, active_ids):
        """Show the first active tracked app in Discord Rich Presence."""
        app = next((a for a in apps if a['id'] in active_ids and not a.get('ignored')), None)
        if app is None:
            self.discord_rpc.clear()
            return
        with self._lock:
            sess = self._active_sessions.get(app['id'])
            total = self._display_totals.get(app['id'], 0)
        if sess:
            self.discord_rpc.update_activity(
                app_name=app['name'],
                total_seconds=total,
                session_start_epoch=int(sess["start_dt"].timestamp()),
            )

    def run(self):
        logging.info("TrackerThread started.")
        while not self._stop_event.is_set():
            try:
                self._tick(time.monotonic(), datetime.now())
            except Exception:
                logging.exception("Error in tracking loop")
            self._stop_event.wait(1)

        # Save first: nothing below may delay or prevent the final flush
        try:
            for aid in list(self._active_sessions):
                self._close_session(aid)
            self._flush_pending()
        except Exception:
            logging.exception("Final flush failed")
        self.discord_rpc.close()

    def stop(self):
        self._stop_event.set()
        self.wait()
