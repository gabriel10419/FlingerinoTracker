import json
import os
import struct
import threading
import time
import uuid
from src.data.storage import DATA_DIR, _atomic_write_json

SETTINGS_FILE = os.path.join(DATA_DIR, 'settings.json')

DEFAULT_DISCORD_CLIENT_ID = "1585430322659725492"

DEFAULT_SETTINGS = {
    "discord_rpc_enabled": True,
    "discord_client_id": DEFAULT_DISCORD_CLIENT_ID,
    "discord_default_image": "",
}


def load_settings():
    if not os.path.exists(SETTINGS_FILE):
        return dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        merged = dict(DEFAULT_SETTINGS)
        if isinstance(data, dict):
            merged.update(data)
        return merged
    except (json.JSONDecodeError, OSError):
        return dict(DEFAULT_SETTINGS)


def save_settings(settings):
    merged = dict(DEFAULT_SETTINGS)
    merged.update(settings)
    _atomic_write_json(SETTINGS_FILE, merged)


def _format_total(seconds):
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m = rem // 60
    if h > 0:
        return f"{h}h {m:02d}m"
    return f"{m}m"


class DiscordRPCClient:
    """
    Lightweight Discord Rich Presence client over Windows named pipes
    (\\\\.\\pipe\\discord-ipc-0..9). Pure stdlib — no asyncio/pypresence needed.
    """

    def __init__(self, client_id="", enabled=False, default_image=""):
        self._lock = threading.Lock()
        self.client_id = (client_id or "").strip()
        self.enabled = bool(enabled)
        self.default_image = (default_image or "").strip()
        self._pipe = None
        self._connected_client_id = None
        self._last_signature = None
        self._last_update_time = 0.0
        self._last_connect_attempt = 0.0

    def configure(self, client_id, enabled, default_image=""):
        with self._lock:
            new_cid = (client_id or "").strip()
            new_enabled = bool(enabled)
            new_img = (default_image or "").strip()

            changed_cid = new_cid != self.client_id
            self.client_id = new_cid
            self.enabled = new_enabled
            self.default_image = new_img

            if not self.enabled or not self.client_id or changed_cid:
                self._disconnect_locked()
            self._last_signature = None

    def _connect_locked(self):
        if self._pipe is not None and self._connected_client_id == self.client_id:
            return True
        if not self.client_id:
            return False

        now = time.monotonic()
        if now - self._last_connect_attempt < 10.0:
            return False
        self._last_connect_attempt = now

        for idx in range(10):
            pipe_path = rf'\\.\pipe\discord-ipc-{idx}'
            try:
                pipe = open(pipe_path, 'r+b', buffering=0)
                self._send_packet_to(pipe, 0, {"v": 1, "client_id": self.client_id})
                # Read handshake response (non-blocking assumption: Discord responds immediately)
                header = pipe.read(8)
                if len(header) == 8:
                    _, length = struct.unpack('<II', header)
                    if length > 0:
                        pipe.read(length)
                self._pipe = pipe
                self._connected_client_id = self.client_id
                return True
            except OSError:
                continue
        return False

    def _disconnect_locked(self):
        if self._pipe is not None:
            try:
                self._clear_activity_locked()
            except OSError:
                pass
            try:
                self._pipe.close()
            except OSError:
                pass
        self._pipe = None
        self._connected_client_id = None
        self._last_signature = None

    @staticmethod
    def _send_packet_to(pipe, opcode, payload):
        data = json.dumps(payload).encode('utf-8')
        header = struct.pack('<II', opcode, len(data))
        pipe.write(header + data)

    def _clear_activity_locked(self):
        if self._pipe is None:
            return
        payload = {
            "cmd": "SET_ACTIVITY",
            "args": {"pid": os.getpid(), "activity": None},
            "nonce": str(uuid.uuid4()),
        }
        self._send_packet_to(self._pipe, 1, payload)
        self._read_reply_safe_locked()

    def _read_reply_safe_locked(self):
        try:
            header = self._pipe.read(8)
            if len(header) == 8:
                _, length = struct.unpack('<II', header)
                if length > 0:
                    self._pipe.read(length)
        except OSError:
            pass

    def update_activity(self, app_name, total_seconds, session_start_epoch, image_key_or_url=""):
        """Update Discord activity (rate-limited to avoid IPC spam)."""
        with self._lock:
            if not self.enabled or not self.client_id:
                return
            if not self._connect_locked():
                return

            now = time.monotonic()
            total_label = f"Total: {_format_total(total_seconds)}"
            image = (image_key_or_url or "").strip() or self.default_image
            sig = (app_name, total_label, int(session_start_epoch), image)
            if sig == self._last_signature and (now - self._last_update_time) < 30.0:
                return

            activity = {
                "details": str(app_name)[:128],
                "state": total_label,
                "timestamps": {"start": int(session_start_epoch)},
            }
            if image:
                activity["assets"] = {
                    "large_image": image,
                    "large_text": str(app_name)[:128],
                }

            payload = {
                "cmd": "SET_ACTIVITY",
                "args": {"pid": os.getpid(), "activity": activity},
                "nonce": str(uuid.uuid4()),
            }
            try:
                self._send_packet_to(self._pipe, 1, payload)
                self._read_reply_safe_locked()
                self._last_signature = sig
                self._last_update_time = now
            except OSError:
                self._disconnect_locked()

    def clear(self):
        with self._lock:
            if self._pipe is None or self._last_signature is None:
                return
            try:
                self._clear_activity_locked()
                self._last_signature = None
            except OSError:
                self._disconnect_locked()

    def close(self):
        with self._lock:
            self._disconnect_locked()
