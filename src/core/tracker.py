import psutil
import time
import os
import logging
import threading
from datetime import datetime
from PyQt5.QtCore import QThread, pyqtSignal
from src.data.storage import (
    LOG_FILE, load_apps, apply_time_deltas, record_session
)
from src.core.discord_rpc import DiscordRPCClient, load_settings

FLUSH_INTERVAL_SECONDS = 15


# Setup basic file logging anchored to the app directory (not cwd)
def setup_logging():
    root = logging.getLogger()
    if root.handlers:
        return
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    logging.basicConfig(
        filename=LOG_FILE,
        level=logging.DEBUG,
        format='%(asctime)s - %(levelname)s - %(message)s',
        encoding='utf-8'
    )


class TrackerThread(QThread):
    time_updated = pyqtSignal(str, int)
    session_updated = pyqtSignal()

    def __init__(self, flush_interval=FLUSH_INTERVAL_SECONDS):
        super().__init__()
        setup_logging()
        self.running = True
        self.flush_interval = flush_interval
        self._lock = threading.Lock()
        self._pending_deltas = {}      # app_id -> seconds not yet flushed
        self._pending_last_played = {} # app_id -> last timestamp str
        self._display_totals = {}      # app_id -> current total incl. pending
        self._active_sessions = {}     # app_id -> dict {app_id, name, path, start_dt, end_dt, duration}
        self._last_flush = time.monotonic()
        self._reload_apps_flag = True
        self.apps = []
        settings = load_settings()
        self.discord_rpc = DiscordRPCClient(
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

    def _flush_pending(self, persist_active_sessions=False):
        with self._lock:
            deltas = dict(self._pending_deltas)
            last_played = dict(self._pending_last_played)
            self._pending_deltas.clear()
            self._pending_last_played.clear()
            sessions_to_persist = (
                list(self._active_sessions.values()) if persist_active_sessions else []
            )
            self._last_flush = time.monotonic()

        if deltas:
            apply_time_deltas(deltas, last_played)

        for s in sessions_to_persist:
            record_session(
                app_id=s["app_id"],
                name=s["name"],
                path=s["path"],
                start_dt=s["start_dt"],
                end_dt=s["end_dt"],
                duration_seconds=s["duration"],
            )

    def _close_session(self, app_id):
        with self._lock:
            s = self._active_sessions.pop(app_id, None)
        if s and s["duration"] > 0:
            record_session(
                app_id=s["app_id"],
                name=s["name"],
                path=s["path"],
                start_dt=s["start_dt"],
                end_dt=s["end_dt"],
                duration_seconds=s["duration"],
            )
            self.session_updated.emit()

    def flush_now(self):
        """Flush buffered time deltas and active sessions immediately."""
        self._flush_pending(persist_active_sessions=True)

    def run(self):
        logging.info("TrackerThread started.")
        while self.running:
            try:
                need_reload = False
                with self._lock:
                    if self._reload_apps_flag:
                        need_reload = True
                        self._reload_apps_flag = False

                if need_reload:
                    loaded = load_apps()
                    with self._lock:
                        self.apps = loaded
                        valid_ids = {a['id'] for a in loaded}
                        # Keep cached totals in sync with disk + any pending buffered seconds
                        self._display_totals = {
                            a['id']: a.get('total_time_seconds', 0) + self._pending_deltas.get(a['id'], 0)
                            for a in loaded
                        }
                        removed_active = [aid for aid in self._active_sessions if aid not in valid_ids]
                    for aid in removed_active:
                        self._close_session(aid)

                # Snapshot of current processes every 1s for smooth second-by-second counting
                running_processes = []
                for p in psutil.process_iter(['name', 'exe']):
                    try:
                        p_info = p.info
                        running_processes.append({
                            'name': p_info['name'].lower() if p_info['name'] else "",
                            'exe': p_info['exe'].lower() if p_info['exe'] else ""
                        })
                    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                        continue

                now_dt = datetime.now()
                now_str = now_dt.strftime('%Y-%m-%d %H:%M:%S')
                active_now_ids = set()

                with self._lock:
                    apps_snapshot = list(self.apps)

                for app in apps_snapshot:
                    app_id = app.get('id')
                    raw_path = (app.get('path') or "").strip()
                    app_path = raw_path.lower()
                    if not app_path:
                        continue
                    app_exe_name = os.path.basename(app_path)
                    if not app_exe_name:
                        continue

                    is_running = False
                    for proc in running_processes:
                        if proc['exe'] and (proc['exe'] == app_path):
                            is_running = True
                            break
                        if proc['name'] == app_exe_name:
                            is_running = True
                            break

                    if is_running:
                        active_now_ids.add(app_id)
                        logging.debug(f"Tracking: {app['name']} | {raw_path} is active.")
                        with self._lock:
                            self._pending_deltas[app_id] = self._pending_deltas.get(app_id, 0) + 1
                            self._pending_last_played[app_id] = now_str
                            new_total = self._display_totals.get(app_id, app.get('total_time_seconds', 0)) + 1
                            self._display_totals[app_id] = new_total

                            sess = self._active_sessions.get(app_id)
                            if sess is None:
                                self._active_sessions[app_id] = {
                                    "app_id": app_id,
                                    "name": app['name'],
                                    "path": raw_path,
                                    "start_dt": now_dt,
                                    "end_dt": now_dt,
                                    "duration": 1,
                                }
                            else:
                                sess["end_dt"] = now_dt
                                sess["duration"] += 1

                        # Update UI immediately every second
                        self.time_updated.emit(app_id, new_total)

                # Close sessions for apps that stopped running
                with self._lock:
                    ended_ids = [aid for aid in self._active_sessions if aid not in active_now_ids]
                for aid in ended_ids:
                    self._close_session(aid)

                # Update Discord Rich Presence for the first active tracked app
                if active_now_ids:
                    with self._lock:
                        rpc_app = next(
                            (a for a in self.apps if a.get('id') in active_now_ids),
                            None,
                        )
                        rpc_sess = self._active_sessions.get(rpc_app.get('id')) if rpc_app else None
                        rpc_total = self._display_totals.get(rpc_app.get('id'), 0) if rpc_app else 0
                    if rpc_app and rpc_sess:
                        self.discord_rpc.update_activity(
                            app_name=rpc_app.get('name', 'Game'),
                            total_seconds=rpc_total,
                            session_start_epoch=int(rpc_sess["start_dt"].timestamp()),
                        )
                else:
                    self.discord_rpc.clear()

                # Flush buffered writes periodically (reduces SSD writes while keeping data safe)
                if (time.monotonic() - self._last_flush) >= self.flush_interval:
                    self._flush_pending(persist_active_sessions=bool(active_now_ids))

            except Exception as e:
                logging.error(f"Error in tracking loop: {e}")

            time.sleep(1)

        # Final flush on shutdown so zero seconds are lost
        self.discord_rpc.close()
        self._flush_pending(persist_active_sessions=True)

    def stop(self):
        self.running = False
        self.wait()
