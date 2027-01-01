"""Run with: python -m unittest discover tests"""
import http.client
import io
import json
import logging
import os
import shutil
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
from src.data import migration, storage
from src.utils import startup, updater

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


    def test_time_returns_when_a_removed_game_is_added_again(self):
        mario = storage.add_app("Mario", "C:/Dolphin.exe", "")
        storage.apply_time_deltas({mario["id"]: 5000}, {mario["id"]: "2026-01-10 13:00:00"})
        storage.save_sessions([session(NOON, NOON + timedelta(hours=1), 3600, name="Mario")])
        storage.remove_app(mario["id"])
        zelda = storage.add_app("Zelda", "C:/Dolphin.exe", "")
        self.assertEqual(zelda["total_time_seconds"], 0)
        storage.remove_app(zelda["id"])
        again = storage.add_app("mario", "C:/Dolphin.exe", "")
        self.assertEqual((again["total_time_seconds"], again["last_played"]), (5000, "2026-01-10 13:00:00"))

    def test_recovered_game_does_not_share_an_exe(self):
        storage.add_app("Zelda", "C:/Dolphin.exe", "")
        mario, created = storage.upsert_recovered_app("Mario", 3600, path="c:\\dolphin.exe")
        self.assertEqual((created, mario["path"]), (True, ""))
        linked = storage.add_app("Mario", "C:/other.exe", "")
        self.assertEqual((linked["id"], linked["total_time_seconds"]), (mario["id"], 3600))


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


class MigrationTest(BaseTest):
    def setUp(self):
        super().setUp()
        for path in (storage.LOG_FILE, os.path.join(storage.DATA_DIR, 'settings.json')):
            if os.path.exists(path):
                os.remove(path)
        shutil.rmtree(storage.CACHE_DIR, ignore_errors=True)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.old = temp.name

    def app(self, id_, total, name="G", path="C:/g.exe"):
        return {"id": id_, "name": name, "path": path, "total_time_seconds": total,
                "icon_path": os.path.join(self.old, 'cache', 'g.png'), "last_played": None}

    def write_old(self, apps, sessions, log="2026-01-01 10:00:00,000 - INFO - old\n", folder=None):
        folder = folder or self.old
        os.makedirs(os.path.join(folder, 'data', 'backups'), exist_ok=True)
        os.makedirs(os.path.join(folder, 'cache'), exist_ok=True)
        for name, content in (('data/apps.json', json.dumps({"apps": apps})),
                              ('data/sessions.json', json.dumps({"sessions": sessions})),
                              ('data/settings.json', '{"discord_rpc_enabled": false}'),
                              ('data/backups/apps-2026-01-01.json', '{"apps": []}'),
                              ('cache/g.png', 'icon'), ('tracker_debug.log', log)):
            with open(os.path.join(folder, name), 'w', encoding='utf-8') as f:
                f.write(content)

    def snapshot(self):
        result = {}
        for folder, _, files in os.walk(self.old):
            for name in files:
                with open(os.path.join(folder, name), 'rb') as f:
                    result[os.path.join(folder, name)] = f.read()
        return result

    def migrate(self, folder=None):
        return migration.migrate_old_data(folder or self.old)

    def total(self):
        apps = storage.load_apps()
        self.assertEqual(len(apps), 1)
        return apps[0]['total_time_seconds']

    def test_everything_is_copied_once_and_originals_stay(self):
        self.write_old([self.app("a", 500)], [session(NOON, NOON + timedelta(seconds=500), 500)])
        before = self.snapshot()
        self.assertTrue(self.migrate())
        self.assertEqual(self.total(), 500)
        self.assertEqual(shown_seconds(storage.load_sessions()), 500)
        self.assertEqual(storage.load_apps()[0]['icon_path'], os.path.join(storage.CACHE_DIR, 'g.png'))
        for path in (storage.LOG_FILE, os.path.join(storage.CACHE_DIR, 'g.png'),
                     os.path.join(storage.DATA_DIR, 'settings.json'),
                     os.path.join(storage.BACKUP_DIR, 'apps-2026-01-01.json')):
            self.assertTrue(os.path.exists(path), path)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.migrate())

    def test_old_version_used_again_adds_only_the_new_time(self):
        first = session(NOON, NOON + timedelta(seconds=500), 500)
        self.write_old([self.app("a", 500)], [first])
        self.migrate()
        storage.apply_time_deltas({"a": 100})  # played on the new version
        later = NOON + timedelta(hours=5)
        self.write_old([self.app("a", 530)], [first, session(later, later + timedelta(seconds=30), 30)])
        self.assertTrue(self.migrate())
        self.assertEqual(self.total(), 630)
        self.assertEqual(shown_seconds(storage.load_sessions()), 530)
        self.assertFalse(self.migrate())

    def test_separate_history_is_added_to_existing_data(self):
        storage.save_apps([self.app("new", 100, path="D:/other/g.exe")])
        storage.save_sessions([session(NOON, NOON + timedelta(seconds=100), 100)])
        later = NOON + timedelta(hours=5)
        self.write_old([self.app("old", 700)], [session(later, later + timedelta(seconds=700), 700)])
        self.assertTrue(self.migrate())
        self.assertEqual(self.total(), 800)
        self.assertEqual(shown_seconds(storage.load_sessions()), 800)
        self.assertFalse(self.migrate())

    def test_games_sharing_an_emulator_are_not_mixed(self):
        storage.save_apps([self.app("z", 60, name="Zelda", path="C:/Dolphin.exe")])
        self.write_old([self.app("m", 3600, name="Mario", path="c:\\dolphin.exe")],
                       [session(NOON, NOON + timedelta(hours=1), 3600, name="Mario")])
        self.assertTrue(self.migrate())
        self.assertEqual({a["name"]: (a["total_time_seconds"], a["path"]) for a in storage.load_apps()},
                         {"Zelda": (60, "C:/Dolphin.exe"), "Mario": (3600, "")})
        self.assertEqual([s["name"] for s in storage.load_sessions()], ["Mario"])

    def test_copies_of_the_same_folder_do_not_double_the_time(self):
        sessions = [session(NOON, NOON + timedelta(seconds=500), 500)]
        self.write_old([self.app("a", 500)], sessions)
        self.migrate()
        copy = os.path.join(self.old, "copy")
        self.write_old([self.app("a", 500)], sessions, folder=copy)
        self.migrate(copy)
        self.assertEqual(self.total(), 500)
        self.assertEqual(shown_seconds(storage.load_sessions()), 500)

    def test_interrupted_copy_is_completed(self):
        self.write_old([self.app("a", 500)], [session(NOON, NOON + timedelta(seconds=500), 500)])
        with mock.patch.object(migration, '_relink_icons', side_effect=OSError("disk full")):
            self.assertFalse(self.migrate())
        self.assertTrue(storage.pop_storage_notices())
        self.assertTrue(self.migrate())
        self.assertEqual(self.total(), 500)

    def test_corrupt_old_file_uses_its_backup(self):
        self.write_old([self.app("a", 500)], [])
        apps = os.path.join(self.old, 'data', 'apps.json')
        shutil.copy2(apps, apps + '.bak')
        with open(apps, 'w') as f:
            f.write('{"apps": [')
        self.assertTrue(self.migrate())
        self.assertEqual(self.total(), 500)

    def test_logs_are_merged_in_time_order(self):
        with open(storage.LOG_FILE, 'w', encoding='utf-8') as f:
            f.write("2026-01-01 09:00:00,000 - INFO - a\n2026-01-01 11:00:00,000 - ERROR - c\n  trace\n")
        self.write_old([], [], log="2026-01-01 09:00:00,000 - INFO - a\n2026-01-01 10:00:00,000 - INFO - b")
        self.migrate()
        with open(storage.LOG_FILE, encoding='utf-8') as f:
            self.assertEqual([line.split(' - ')[-1].strip() for line in f], ["a", "b", "c", "trace"])

    def test_folder_without_data_is_ignored(self):
        self.assertFalse(self.migrate())
        self.assertFalse(migration._has_local_data())

    def test_data_folder_is_per_user(self):
        env = {k: v for k, v in os.environ.items() if k != 'FLINGERINO_HOME'}
        env['LOCALAPPDATA'] = r"C:\Users\x\AppData\Local"
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(storage.get_base_path(), r"C:\Users\x\AppData\Local\FlingerinoTracker")


class StartupTest(unittest.TestCase):
    KEY = r"Software\FlingerinoTrackerTests"

    def setUp(self):
        startup.winreg.CreateKey(startup.winreg.HKEY_CURRENT_USER, self.KEY).Close()
        self.addCleanup(startup.winreg.DeleteKey, startup.winreg.HKEY_CURRENT_USER, self.KEY)
        env = {k: v for k, v in os.environ.items() if k != 'FLINGERINO_HOME'}
        for patch in (mock.patch.object(startup, 'RUN_KEY_PATH', self.KEY),
                      mock.patch.object(sys, 'frozen', True, create=True),
                      mock.patch.dict(os.environ, env, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)

    def register(self, exe, version=startup.APP_VERSION):
        with mock.patch.object(sys, 'executable', exe), \
                mock.patch.object(startup, 'APP_VERSION', version):
            self.assertTrue(startup.set_startup_enabled(True))

    def test_entry_for_a_moved_folder_is_repaired(self):
        self.register(r"C:\no such folder\FlingerinoTracker.exe")
        self.assertFalse(startup.is_startup_enabled())
        self.assertTrue(startup.update_startup_entry())
        self.assertTrue(startup.is_startup_enabled())

    def test_same_or_newer_copy_is_kept(self):
        for version in (startup.APP_VERSION, "99.0"):
            self.register(__file__, version)
            before = startup._registered_command()
            self.assertFalse(startup.update_startup_entry())
            self.assertFalse(startup.is_startup_enabled())
            self.assertEqual(startup._registered_command(), before)

    def test_older_copy_is_replaced(self):
        self.register(__file__, "1.0.9")
        self.assertTrue(startup.update_startup_entry())
        self.assertTrue(startup.is_startup_enabled())

    def test_copy_without_recorded_version_is_older(self):
        with mock.patch.object(startup, 'get_startup_command',
                               return_value=f'"{__file__}" --minimized'):
            startup.set_startup_enabled(True)
        self.assertTrue(startup.update_startup_entry())
        self.assertTrue(startup.is_startup_enabled())

    def test_exe_replaced_in_place_refreshes_the_version(self):
        self.register(sys.executable, "1.0.9")
        self.assertTrue(startup.is_startup_enabled())
        self.assertTrue(startup.update_startup_entry())
        self.assertEqual(startup._registered_command(), startup.get_startup_command())
        self.assertFalse(startup.update_startup_entry())

    def test_disabled_startup_stays_disabled(self):
        self.assertFalse(startup.update_startup_entry())
        self.assertEqual(startup._registered_command(), "")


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
