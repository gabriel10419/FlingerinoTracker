"""Run with: python -m unittest discover tests"""
import http.client
import io
import json
import logging
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

_home = tempfile.TemporaryDirectory(prefix="flingerino-tests-", ignore_cleanup_errors=True)
os.environ['FLINGERINO_HOME'] = _home.name
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.core import discord_rpc, log_recovery, tracker as tracker_mod
from src.data import storage
from src.utils import updater

logging.disable(logging.CRITICAL)  # expected failures would clutter the output

FMT = '%Y-%m-%d %H:%M:%S'
NOON = datetime(2026, 1, 10, 12, 0, 0)


def shown_seconds(sessions):
    return sum(x["duration_seconds"] for s in sessions for x in storage.split_session_by_day(s))


def session(start, end, duration, name="G"):
    return {"name": name, "path": "p", "start": start.strftime(FMT),
            "end": end.strftime(FMT), "duration_seconds": duration}


class BaseTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(storage.DATA_DIR.startswith(_home.name))
        for folder, _, files in os.walk(storage.DATA_DIR):
            for f in files:
                os.remove(os.path.join(folder, f))
        storage.pop_storage_notices()
        discord_rpc.save_settings({"discord_rpc_enabled": False})
        patcher = mock.patch.object(storage, 'IO_RETRY_DELAY', 0.001)
        patcher.start()
        self.addCleanup(patcher.stop)


class StorageTest(BaseTest):
    def test_corrupt_file_falls_back_to_daily_backup(self):
        storage.add_app("A", "C:/a.exe", "")
        storage.add_app("B", "C:/b.exe", "")
        for path in (storage.DATA_FILE, storage.DATA_FILE + '.bak'):
            with open(path, 'w') as f:
                f.write('{')
        self.assertEqual([a["name"] for a in storage.load_apps()], ["A"])
        self.assertEqual(len(storage.pop_storage_notices()), 1)
        self.assertTrue([f for f in os.listdir(storage.DATA_DIR) if f.endswith('.corrupt')])

    def test_locked_file_is_not_treated_as_empty(self):
        storage.add_app("A", "C:/a.exe", "")
        with mock.patch.object(storage, '_read_json_list', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                storage.add_app("B", "C:/b.exe", "")
        self.assertEqual([a["name"] for a in storage.load_apps()], ["A"])

    def test_temporary_lock_is_retried(self):
        with mock.patch.object(storage.os, 'replace', side_effect=[PermissionError(), None]) as m:
            storage._atomic_write_json(os.path.join(storage.DATA_DIR, 'x.json'), {})
            self.assertEqual(m.call_count, 2)

    def test_invalid_entries_are_repaired_once(self):
        storage.save_apps([{"name": "no id"}, "junk", {"id": "k", "name": None}])
        first = storage.load_apps()
        self.assertEqual(len(first), 2)
        self.assertEqual(first, storage.load_apps())

    def test_same_exe_with_other_slashes_is_a_duplicate(self):
        first = storage.add_app("A", "C:/Games/a.exe", "")
        self.assertEqual(storage.add_app("B", "c:\\games\\A.EXE", "")["id"], first["id"])


class SessionTest(BaseTest):
    def test_suspended_time_is_not_playtime(self):
        self.assertEqual(shown_seconds([session(NOON, NOON + timedelta(hours=20), 121)]), 121)

    def test_split_at_midnight(self):
        start = datetime(2026, 1, 10, 23, 0, 0)
        slices = storage.split_session_by_day(session(start, start + timedelta(hours=3), 10800))
        self.assertEqual([(s["date"], s["duration_seconds"]) for s in slices],
                         [("2026-01-10", 3600), ("2026-01-11", 7200)])
        ends_at_midnight = session(start, start + timedelta(hours=1), 3600)
        self.assertEqual(len(storage.split_session_by_day(ends_at_midnight)), 1)

    def test_import_does_not_duplicate_restarted_game(self):
        second = NOON + timedelta(seconds=130)
        log = os.path.join(_home.name, 'legacy.log')
        with open(log, 'w', encoding='utf-8') as f:
            for base in (NOON, second):
                storage.record_session('x', 'G', 'p', base, base + timedelta(seconds=100), 100)
                for i in range(101):
                    f.write(f"{base + timedelta(seconds=i)},000 - DEBUG - Tracking: G | p is active.\n")
        for _ in range(2):
            found = log_recovery.extract_sessions_from_log(log)["sessions"]
            self.assertEqual(storage.upsert_sessions_bulk(found), 0)
            self.assertEqual(shown_seconds(storage.load_sessions()), 200)

    def test_import_restores_missing_and_truncated_sessions(self):
        storage.record_session('x', 'G', 'p', NOON, NOON + timedelta(seconds=50), 50)
        later = NOON + timedelta(hours=2)
        added = storage.upsert_sessions_bulk([
            session(NOON, NOON + timedelta(seconds=90), 90),
            session(later, later + timedelta(seconds=30), 30),
        ])
        self.assertEqual(added, 1)
        self.assertEqual(shown_seconds(storage.load_sessions()), 120)

    def test_log_reads_old_and_new_formats(self):
        log = os.path.join(_home.name, 'mixed.log')
        later = NOON + timedelta(hours=1)
        with open(log, 'w', encoding='utf-8') as f:
            for i in range(10):
                f.write(f"{NOON + timedelta(seconds=i)},000 - DEBUG - Tracking: G | C:/g.exe is active.\n")
            for secs in (300, 420):  # two checkpoints of one session
                line = log_recovery.format_session_log(
                    "G", "C:/g.exe", later, later + timedelta(seconds=secs), secs)
                f.write(f"{later},000 - INFO - {line}\n")
        app = log_recovery.scan_log_file(log)["apps"][0]
        self.assertEqual((app["total_time_seconds"], app["suggested_path"]), (430, "C:/g.exe"))
        found = log_recovery.extract_sessions_from_log(log)["sessions"]
        self.assertEqual([s["duration_seconds"] for s in found], [10, 420])
        with self.assertRaises(log_recovery.ScanCancelled):
            log_recovery.scan_log_file(log, should_stop=lambda: True)


class MatchTest(unittest.TestCase):
    A = {"id": "a", "path": "D:/A/Game.exe"}
    B = {"id": "b", "path": "D:/B/Game.exe"}

    def match(self, apps, exe, name="Game.exe"):
        return tracker_mod.find_running_app_ids(apps, [{"name": name, "exe": exe}])

    def test_exact_path_wins(self):
        self.assertEqual(self.match([self.A, self.B], "D:\\A\\Game.exe"), {"a"})

    def test_name_is_enough_when_unambiguous(self):
        self.assertEqual(self.match([self.A], "D:\\A-v2\\Game.exe"), {"a"})
        self.assertEqual(self.match([self.A], ""), {"a"})

    def test_ambiguous_name_counts_for_nobody(self):
        self.assertEqual(self.match([self.A, self.B], "D:\\C\\Game.exe"), set())


class TrackerTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.app = storage.add_app("G", "D:/A/Game.exe", "")
        self.tracker = tracker_mod.TrackerThread(flush_interval=9999)
        self.addCleanup(self.tracker.discord_rpc.close)
        self.procs = [{"name": "Game.exe", "exe": "D:\\A\\Game.exe"}]
        self.tracker._list_processes = lambda: self.procs

    def tick(self, mono, wall=None):
        self.tracker._tick(mono, NOON + timedelta(seconds=mono if wall is None else wall))

    def total(self):
        return storage.load_apps()[0]["total_time_seconds"]

    def test_slow_ticks_do_not_lose_time(self):
        for i in range(101):
            self.tick(i * 1.05)
        self.tracker.flush_now()
        self.assertEqual(self.total(), 105)

    def test_live_session_is_counted_once(self):
        for i in range(61):
            self.tick(i)
        self.tracker.flush_now()
        merged = storage.merge_active_sessions(
            storage.load_sessions(), self.tracker.get_active_sessions_snapshot())
        self.assertEqual(shown_seconds(merged), 60)

    def test_suspend_splits_the_session(self):
        for mono in list(range(11)) + list(range(36000, 36011)):
            self.tick(mono)
        self.procs = []
        self.tick(36011)
        self.tracker.flush_now()
        self.assertEqual([s["duration_seconds"] for s in storage.load_sessions()], [10, 10])
        self.assertEqual(self.total(), 20)

    def test_clock_change_does_not_add_time(self):
        for i in range(11):
            self.tick(i)
        for i in range(11, 21):
            self.tick(i, wall=i + 3600)
        self.tracker.flush_now()
        self.assertEqual(self.total(), 19)

    def test_failed_write_keeps_time_and_session(self):
        for i in range(11):
            self.tick(i)
        with mock.patch.object(storage.os, 'replace', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.tracker.flush_now()
            self.procs = []
            self.tick(11)
        self.tracker.flush_now()
        self.assertEqual(self.total(), 10)
        self.assertEqual(shown_seconds(storage.load_sessions()), 10)


class DiscordTest(BaseTest):
    def test_frozen_discord_does_not_block(self):
        release = threading.Event()

        class FrozenPipe:
            def write(self, data):
                pass

            def read(self, size):
                release.wait(20)
                return b""

            def close(self):
                pass

        with mock.patch.object(discord_rpc, 'open', lambda *a, **k: FrozenPipe(), create=True):
            worker = discord_rpc.DiscordRPCWorker("1", True)
            started = time.monotonic()
            worker.update_activity(app_name="G", total_seconds=1, session_start_epoch=1)
            time.sleep(0.1)
            worker.configure("1", False)
            worker.clear()
            worker.close(timeout=0.2)
            self.assertLess(time.monotonic() - started, 2)
            release.set()
            worker._thread.join(5)

    def test_activity_is_sent_and_cleared(self):
        sent = []

        class Pipe:
            buffer = b""

            def write(self, data):
                sent.append(json.loads(data[8:]))
                self.buffer += struct.pack('<II', 1, 2) + b"{}"

            def read(self, size):  # one byte at a time: replies may be split
                chunk, self.buffer = self.buffer[:1], self.buffer[1:]
                return chunk

            def close(self):
                pass

        with mock.patch.object(discord_rpc, 'open', lambda *a, **k: Pipe(), create=True):
            worker = discord_rpc.DiscordRPCWorker("1", True)
            worker.update_activity(app_name="G", total_seconds=3700, session_start_epoch=1)
            time.sleep(0.2)
            worker.close()
        self.assertEqual(sent[1]["args"]["activity"]["state"], "Total: 1h 01m")
        self.assertIsNone(sent[-1]["args"]["activity"])


class UpdaterTest(unittest.TestCase):
    def check(self, body=None, error=None):
        response = io.BytesIO(json.dumps(body).encode())
        response.status = 200
        with mock.patch.object(updater.urllib.request, 'urlopen',
                               side_effect=error, return_value=response):
            return updater.check_for_updates(current_version="1.0.0")

    def test_versions_and_bad_replies(self):
        self.assertIsNone(self.check({"tag_name": "v1.0.0.0"}))
        self.assertEqual(self.check({"tag_name": "v1.1.0"})["version"], "1.1.0")
        self.assertIsNone(self.check([]))
        self.assertIsNone(self.check(error=http.client.IncompleteRead(b"")))


if __name__ == "__main__":
    unittest.main()
