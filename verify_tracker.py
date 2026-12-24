"""Manual end-to-end check: tracks this Python process for a few seconds."""
import os
import sys
import tempfile
import time

# Use a throwaway data folder, never the user's real data (set before importing src)
_home = tempfile.TemporaryDirectory(prefix="flingerino-verify-", ignore_cleanup_errors=True)
os.environ['FLINGERINO_HOME'] = _home.name
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import logging

import psutil

from src.core.discord_rpc import save_settings
from src.core.tracker import TrackerThread
from src.data.storage import add_app, load_apps


def main():
    save_settings({"discord_rpc_enabled": False})
    exe_path = psutil.Process().exe()
    print(f"Tracking: {exe_path}")
    add_app("Verify Test", exe_path, "")

    tracker = TrackerThread()
    tracker.start()
    time.sleep(5.5)
    tracker.stop()
    logging.shutdown()

    total = load_apps()[0]['total_time_seconds']
    ok = 4 <= total <= 6
    print(f"{'SUCCESS' if ok else 'FAILURE'}: {total}s tracked in about 5.5s")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
