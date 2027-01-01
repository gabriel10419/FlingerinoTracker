import json
import logging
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
    "steam_enabled": False,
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
    except (ValueError, OSError):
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
            pipe = None
            try:
                pipe = open(pipe_path, 'r+b', buffering=0)
                self._send_packet_to(pipe, 0, {"v": 1, "client_id": self.client_id})
                self._read_reply_from(pipe)
                self._pipe = pipe
                self._connected_client_id = self.client_id
                return True
            except OSError:
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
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
        self._read_reply_from(self._pipe)

    @staticmethod
    def _read_exact(pipe, size):
        data = b""
        while len(data) < size:
            chunk = pipe.read(size - len(data))
            if not chunk:
                raise OSError("Discord closed the pipe")
            data += chunk
        return data

    @classmethod
    def _read_reply_from(cls, pipe):
        opcode, length = struct.unpack('<II', cls._read_exact(pipe, 8))
        cls._read_exact(pipe, length)
        if opcode == 2:  # CLOSE, e.g. invalid client id
            raise OSError("Discord refused the connection")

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
                self._read_reply_from(self._pipe)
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


class DiscordRPCWorker:
    """
    Runs DiscordRPCClient on its own daemon thread. Pipe reads can block for as
    long as Discord is frozen, so neither the tracker nor the UI may wait on them.
    Every method returns immediately; only the latest request is kept.
    """

    def __init__(self, client_id="", enabled=False, default_image=""):
        self._client = DiscordRPCClient(client_id, enabled, default_image)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._config = None
        self._request = None
        self._closing = False
        self._thread = threading.Thread(target=self._run, name="DiscordRPC", daemon=True)
        self._thread.start()

    def configure(self, client_id, enabled, default_image=""):
        with self._lock:
            self._config = (client_id, enabled, default_image)
        self._wake.set()

    def update_activity(self, **activity):
        with self._lock:
            self._request = activity
        self._wake.set()

    def clear(self):
        with self._lock:
            self._request = {}
        self._wake.set()

    def close(self, timeout=1.0):
        with self._lock:
            self._closing = True
        self._wake.set()
        self._thread.join(timeout)

    def _run(self):
        while True:
            self._wake.wait()
            with self._lock:
                self._wake.clear()
                config, self._config = self._config, None
                request, self._request = self._request, None
                closing = self._closing
            try:
                if closing:
                    self._client.close()
                    return
                if config is not None:
                    self._client.configure(*config)
                if request:
                    self._client.update_activity(**request)
                elif request is not None:
                    self._client.clear()
            except Exception:
                logging.exception("Discord Rich Presence error")
                if closing:
                    return
