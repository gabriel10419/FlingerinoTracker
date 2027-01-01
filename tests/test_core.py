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

from src.core import discord_rpc, emulators, log_recovery, steam, tracker as tracker_mod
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


class TitleTest(unittest.TestCase):
    def game(self, exe, *titles):
        return emulators.parse_titles(emulators.emulator_kind(exe)[0], list(titles))

    def test_games_are_read_from_the_title(self):
        cases = [
            ("Dolphin.exe", "Dolphin 2412 | JIT64 DC | Vulkan | HLE | Super Mario Galaxy (RMGE01)",
             "id:RMGE01", "Super Mario Galaxy"),
            ("azahar.exe", "Azahar 2123.1 | Pokemon X | Primary Window", "title:pokemon x", "Pokemon X"),
            ("pcsx2-qt.exe", "God of War II", "title:god of war ii", "God of War II"),
            ("duckstation-qt-x64-ReleaseLTCG.exe", "Ape Escape", "title:ape escape", "Ape Escape"),
            ("flycast.exe", "Flycast - CRAZY TAXI", "title:crazy taxi", "CRAZY TAXI"),
            ("mGBA.exe", "mGBA - METROID - ZERO (59.7 fps) - 0.10.3", "title:metroid - zero", "METROID - ZERO"),
            ("PPSSPPWindows64.exe", "PPSSPP v1.18.1 - ULUS10041 : Lumines", "id:ULUS10041", "Lumines"),
            ("rpcs3.exe", "FPS: 59.94 | Vulkan | 0.0.35-1 | Demon's Souls [BLUS30443]", "id:BLUS30443", "Demon's Souls"),
            ("snes9x-x64.exe", "Chrono Trigger (USA) - Snes9x 1.63", "file:chrono trigger", "Chrono Trigger"),
            ("xenia_canary_netplay.exe", "xenia-canary (a@b on c) | [4D5307E6 v1.0] Halo 3 <Vulkan> | 30.00 FPS",
             "id:4D5307E6", "Halo 3"),
            ("Cemu.exe", "Cemu 2.6 - FPS: 30.00 [Vulkan] [NVIDIA GPU] [TitleId: 00050000-101c9400] [Online] Zelda [EU v208]",
             "id:00050000-101C9400", "Zelda"),
            ("Vita3K.exe", "Vita3K v0.2 | Gravity Rush (PCSA00011) | Vulkan | 30 FPS", "id:PCSA00011", "Gravity Rush"),
            ("shadPS4.exe", "shadPS4 v0.9.0 | CUSA00900 - Bloodborne <01.09>", "id:CUSA00900", "Bloodborne"),
            ("Project64.exe", "Super Mario 64 (U) - Project64 3.0.1", "title:super mario 64 (u)", "Super Mario 64 (U)"),
            ("Ryujinx.exe", "Ryujinx 1.2.1 - Celeste v1.0.0 (01002B30028F6000) (64-bit)", "id:01002B30028F6000", "Celeste"),
            ("neweMu.exe", "newemu 1.2 | Some Game (64-bit) | 1.0.3 | NVIDIA | 60 FPS", "title:some game", "Some Game"),
        ]
        for exe, title, key, name in cases:
            self.assertEqual(self.game(exe, title), (key, name), exe)

    def test_menus_are_not_games(self):
        for exe, title in (
            ("Dolphin.exe", "Dolphin 2412"), ("azahar.exe", "Azahar 2123.1"), ("pcsx2-qt.exe", "PCSX2 v2.2.0"),
            ("duckstation-qt.exe", "DuckStation 0.1-7294"), ("flycast.exe", "Flycast"), ("mGBA.exe", "mGBA - 0.10.3"),
            ("PPSSPPWindows64.exe", "PPSSPP v1.18.1"), ("rpcs3.exe", "RPCS3 0.0.35-1 Alpha | HEAD"),
            ("snes9x.exe", "Snes9x 1.63"), ("xenia.exe", "xenia-canary (a@b on c) <Vulkan>"), ("Cemu.exe", "Cemu 2.6"),
            ("melonDS.exe", "melonDS 1.0"), ("retroarch.exe", "RetroArch"), ("shadPS4.exe", "shadPS4 v0.9.0"),
        ):
            self.assertEqual(self.game(exe, title), emulators.NO_GAME, exe)
        self.assertEqual(self.game("pcsx2-qt.exe", "PCSX2 v2.2.0", "PCSX2 Settings"), emulators.NO_GAME)

    def test_running_game_without_a_name(self):
        for exe, title in (("melonDS.exe", "[60/60] melonDS 1.0"), ("retroarch.exe", "RetroArch Snes9x 1.62"),
                           ("Dolphin.exe", "Dolphin 2412 | JIT64 DC | Vulkan | HLE")):
            self.assertEqual(self.game(exe, title), emulators.UNKNOWN, exe)
        self.assertEqual(emulators.game_from_file("D:/r/Sonic (USA) (Disc 2).chd"), ("file:sonic", "Sonic"))

    def test_retroarch_history(self):
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, 'content_history.lpl'), 'w') as f:
                json.dump({"items": [{"path": "D:\\\\a.zip#Mega Man X (USA).sfc", "label": ""}]}, f)
            process = mock.Mock()
            process.exe.return_value = os.path.join(folder, 'retroarch.exe')
            process.create_time.return_value = time.time() - 60
            self.assertEqual(emulators._retroarch_game(process), ("file:mega man x", "Mega Man X"))
            process.create_time.return_value = time.time() + 60
            self.assertIsNone(emulators._retroarch_game(process))


class FixedTitleTest(unittest.TestCase):
    """Emulators whose title is always the same: the game comes from their files."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.process = unittest.mock.Mock()
        self.process.exe.return_value = os.path.join(self.folder, "emu.exe")
        self.process.create_time.return_value = 1000

    def write(self, name, text, when=2000):
        path = os.path.join(self.folder, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        os.utime(path, (when, when))

    def test_zsnes(self):
        self.assertEqual(emulators.emulator_kind("zsnesw.exe")[0], "zsnesw")
        self.assertEqual(emulators.parse_titles("zsnesw", ["ZSNES"]), emulators.UNKNOWN)
        info = "This is the info for the last game you ran.\n\nFile: Asterix (Europe).smc Header: No\n"
        self.write("zsnesw.cfg", "RomInfo=1\n")
        self.write("rominfo.txt", info, when=500)  # from the last time it was open
        self.assertEqual(emulators._zsnes_game(self.process), emulators.NO_GAME)
        self.write("rominfo.txt", info)
        self.assertEqual(emulators._zsnes_game(self.process), ("file:asterix", "Asterix"))
        self.write("rominfo.txt", info, when=500)
        self.write("zsnesw.cfg", "RomInfo=0\n")
        self.assertIsNone(emulators._zsnes_game(self.process))

    def test_phoenix(self):
        kind = emulators.emulator_kind("PhoenixEmuProject.exe")[0]
        self.assertEqual(kind, "phoenixemuproject")
        self.assertEqual(emulators.parse_titles(kind, ["Проект эмуляции - «Феникс» в.2.8.JAG"]), emulators.UNKNOWN)

        def opened(*paths):
            self.process.open_files.return_value = [unittest.mock.Mock(path=p) for p in paths]
            return emulators._phoenix_game(self.process)
        self.assertEqual(opened("C:/p/3DO/x.states"), emulators.NO_GAME)
        self.assertEqual(opened("C:/p/3DO/NVRAM.ram", "D:/g/Doctor Hauzer (English v1.2.1).iso"),
                         ("file:doctor hauzer", "Doctor Hauzer"))
        self.assertIsNone(opened("C:/p/3DO/NVRAM.ram"))

    def test_ryujinx_with_its_own_title_bar(self):
        for title in ("Ryujinx 1.4.0\nSuper Mario Odyssey\nv1.4.1\n(0100000000010000) (64-bit)",
                      "Ryujinx 1.4.0 - Super Mario Odyssey v1.4.1 (0100000000010000) (64-bit)"):
            self.assertEqual(emulators.parse_titles("ryujinx", [title]),
                             ("id:0100000000010000", "Super Mario Odyssey"))
        self.assertEqual(emulators.parse_titles("ryujinx", ["Ryujinx 1.4.0"]), emulators.NO_GAME)


class EmulatorTest(BaseTest):
    EXE = "C:/Dolphin/Dolphin.exe"
    MENU = ["Dolphin 2412"]

    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.titles = self.MENU
        self.open = True
        patcher = mock.patch.object(tracker_mod, 'window_titles', lambda pids: {p: self.titles for p in pids})
        patcher.start()
        self.addCleanup(patcher.stop)
        files = mock.patch.object(emulators, 'game_from_process', return_value=None)
        files.start()
        self.addCleanup(files.stop)
        no_log = mock.patch.object(tracker_mod, 'setup_logging')  # would keep the log file open
        no_log.start()
        self.addCleanup(no_log.stop)
        self.tracker = tracker_mod.TrackerThread()
        self.tracker._list_processes = lambda: (
            [{'name': 'Dolphin.exe', 'exe': self.EXE, 'pid': 7, 'started': 1.0}] if self.open else [])

    def add(self, kind='dolphin'):
        emulator = storage.add_emulator("Dolphin", kind, self.EXE, "")
        self.tracker.reload_apps()
        return emulator

    def play(self, seconds, *titles):
        self.titles = list(titles) or self.MENU
        for _ in range(seconds):
            self.tracker._tick(self.now, NOON + timedelta(seconds=self.now - 1000))
            self.now += 1

    def totals(self):
        self.tracker.flush_now()
        return {a['name']: a['total_time_seconds'] for a in storage.load_apps()}

    @staticmethod
    def title(name, code):
        return f"Dolphin 2412 | JIT64 DC | Vulkan | HLE | {name} ({code})"

    def test_each_game_has_its_own_time_and_the_menu_has_none(self):
        self.add()
        self.play(50)
        self.play(101, self.title("Mario", "RMGE01"))
        self.play(20)
        self.play(61, self.title("Zelda", "RZDE01"))
        self.play(20)
        self.play(31, self.title("Mario", "RMGE01"))
        self.play(10)
        totals = self.totals()
        self.assertEqual(set(totals), {"Mario", "Zelda"})
        self.assertAlmostEqual(totals["Mario"], 130, delta=12)   # up to 5s to notice each end
        self.assertAlmostEqual(totals["Zelda"], 60, delta=6)
        seconds = {}
        for s in storage.load_sessions():
            seconds[s["name"]] = seconds.get(s["name"], 0) + s["duration_seconds"]
        self.assertEqual(seconds, totals)

    def test_old_entry_of_the_emulator_keeps_its_hours_and_can_be_joined(self):
        old = storage.add_app("Mario Galaxy", self.EXE, "")
        storage.apply_time_deltas({old["id"]: 77308})
        storage.save_sessions([session(NOON - timedelta(days=9), NOON - timedelta(days=8), 77308, name="Mario Galaxy")])
        self.add()
        self.play(61, self.title("Super Mario Galaxy", "RMGE01"))
        self.assertEqual(self.totals(), {"Mario Galaxy": 77308, "Super Mario Galaxy": 60})
        new = storage.load_apps()[1]
        self.assertEqual(new["maybe_same_as"], "Mario Galaxy")
        self.tracker.join_game(new["id"], "Mario Galaxy")  # while it is running
        self.play(40, self.title("Super Mario Galaxy", "RMGE01"))
        self.open = False
        self.play(2)
        self.assertEqual(self.totals(), {"Mario Galaxy": 77308 + 100})
        self.assertEqual({s["name"] for s in storage.load_sessions()}, {"Mario Galaxy"})
        self.assertEqual(sum(s["duration_seconds"] for s in storage.load_sessions()), 77308 + 100)
        self.open = True
        self.play(31, self.title("Super Mario Galaxy", "RMGE01"))
        self.assertEqual(list(self.totals()), ["Mario Galaxy"])

    def test_unidentified_games_are_kept_apart(self):
        self.add(kind='melonds')
        running = "[60/60] melonDS 1.0"
        self.play(30, running)
        self.assertEqual(self.totals(), {})
        self.play(91, running)
        self.play(10, "melonDS 1.0")
        self.play(101, running)
        totals = self.totals()
        self.assertEqual(len(totals), 2)
        self.assertTrue(all(n.startswith("Jogo desconhecido") for n in totals))
        first, second = storage.load_apps()
        self.tracker.rename_game(first["id"], "Pokemon")
        self.tracker.join_game(second["id"], "pokemon")
        self.assertEqual(self.totals(), {"Pokemon": sum(totals.values())})

    def test_removed_game_returns_as_the_user_chose(self):
        self.add()
        for from_zero, expected in ((False, 100), (True, 40)):
            self.play(101 if not from_zero else 1, self.title("Mario", "RMGE01"))
            self.open = False
            self.play(2)
            self.totals()
            storage.remove_app(storage.load_apps()[0]["id"], restart_from_zero=from_zero)
            self.tracker.reload_apps()
            self.open = True
            before = sum(s["duration_seconds"] for s in storage.load_sessions())
            self.assertGreaterEqual(before, 100)
            self.play(41, self.title("Mario", "RMGE01"))
            extra = 40 if not from_zero else 0
            self.assertEqual(self.totals(), {"Mario": expected + extra})
        app = storage.load_apps()[0]
        storage.set_count_from_zero(app["id"], False)
        self.assertEqual(storage.load_apps()[0]["total_time_seconds"],
                         sum(s["duration_seconds"] for s in storage.load_sessions()))

    def test_pc_game_with_the_same_name_is_separate(self):
        storage.add_app("Sonic Unleashed", "C:/pc/UnleashedRecomp.exe", "")
        self.add()
        self.play(31, self.title("Sonic Unleashed", "RSVE8P"))
        self.assertEqual(self.totals(), {"Sonic Unleashed": 0, "Sonic Unleashed (Dolphin)": 30})

    def test_removing_the_emulator_restores_the_old_entry(self):
        storage.add_app("Mario Galaxy", self.EXE, "")
        emulator = self.add()
        self.assertEqual(storage.load_apps()[0]["path"], "")
        storage.remove_emulator(emulator["id"])
        self.assertEqual(storage.load_apps()[0]["path"], self.EXE)
        self.assertEqual(storage.load_emulators(), [])


class CardClickTest(unittest.TestCase):
    def test_answering_the_suggestion_does_not_open_the_sessions(self):
        from PyQt5.QtCore import QPoint, Qt
        from PyQt5.QtTest import QTest
        from PyQt5.QtWidgets import QApplication
        from src.ui.app_widget import AppWidget
        self.qt = QApplication.instance() or QApplication(["tests", "-platform", "offscreen"])
        card = AppWidget({"id": "1", "name": "Super Mario Galaxy", "path": "", "emulator": "Dolphin",
                          "maybe_same_as": "Mario & <Galaxy>", "total_time_seconds": 1})
        card.resize(630, 100)
        card.show()
        self.qt.processEvents()
        opened, answers = [], []
        card.clicked.connect(opened.append)
        card.suggestion_answered.connect(lambda *args: answers.append(args))
        for button in (card.same_game_btn, card.other_game_btn):
            # Through the window, like a real click
            QTest.mouseClick(card.windowHandle(), Qt.LeftButton, Qt.NoModifier,
                             button.mapTo(card, button.rect().center()))
        self.assertEqual(answers, [("1", "Mario & <Galaxy>", True), ("1", "Mario & <Galaxy>", False)])
        self.assertEqual(opened, [])
        QTest.mouseClick(card.windowHandle(), Qt.LeftButton, Qt.NoModifier, QPoint(300, 8))
        self.assertEqual(len(opened), 1)


class SameNameTest(EmulatorTest):
    """Games are told apart by id. Uses the setup of EmulatorTest, not its tests."""
    test_each_game_has_its_own_time_and_the_menu_has_none = None
    test_old_entry_of_the_emulator_keeps_its_hours_and_can_be_joined = None
    test_unidentified_games_are_kept_apart = None
    test_removed_game_returns_as_the_user_chose = None
    test_pc_game_with_the_same_name_is_separate = None
    test_removing_the_emulator_restores_the_old_entry = None

    def seconds(self):
        """{title: (total, sum of its sessions)}"""
        self.tracker.flush_now()
        result = {}
        for a in storage.load_apps():
            own = [s["duration_seconds"] for s in storage.load_sessions() if s["app_id"] == a["id"]]
            result[storage.display_name(a)] = (a["total_time_seconds"], sum(own))
        return result

    def test_second_count_of_an_emulator_game(self):
        self.add()
        mario = self.title("Mario", "RMGE01")
        self.play(61, mario)
        self.tracker.flush_now()
        first = storage.load_apps()[0]["id"]
        second = storage.start_separate(first, "2ª vez")["id"]  # while it is running
        self.tracker.reload_apps()
        self.play(41, mario)
        counted = self.seconds()
        self.assertEqual(counted["Mario"], (60, 60))
        self.assertEqual(counted["Mario · 2ª vez"][0], counted["Mario · 2ª vez"][1])
        self.assertAlmostEqual(counted["Mario · 2ª vez"][0], 40, delta=1)
        self.tracker.flush_now()
        storage.set_active(first)
        self.tracker.reload_apps()
        self.play(11, mario)
        self.assertAlmostEqual(self.seconds()["Mario"][0], 70, delta=1)
        self.assertEqual(self.seconds()["Mario · 2ª vez"], counted["Mario · 2ª vez"])
        # Without the active one, the other counts again
        storage.remove_app(first)
        self.tracker.reload_apps()
        self.play(11, mario)
        apps = storage.load_apps()
        self.assertEqual([a["id"] for a in apps], [second])
        self.assertFalse(apps[0].get("paused"))
        self.assertGreater(self.seconds()["Mario · 2ª vez"][0], counted["Mario · 2ª vez"][0])

    def test_second_count_of_a_pc_game(self):
        first = storage.add_app("Sonic", self.EXE, "")["id"]
        self.play(31)
        self.tracker.flush_now()
        second = storage.start_separate(first, "B")["id"]
        self.tracker.reload_apps()
        self.play(31)
        self.assertEqual(self.seconds(), {"Sonic": (30, 30), "Sonic · B": (30, 30)})
        self.tracker.join_game(second, first)
        self.play(11)
        total, sessions = self.seconds()["Sonic"]
        self.assertEqual(total, sessions)
        self.assertGreaterEqual(total, 69)
        self.assertFalse(storage.load_apps()[0].get("paused"))

    def test_same_name_never_mixes_history(self):
        storage.save_sessions([session(NOON, NOON + timedelta(hours=1), 3600, name="Metroid")])
        app = storage.add_app("Other", "C:/o.exe", "")
        storage.rename_app(app["id"], "Metroid")
        self.assertEqual(self.seconds(), {"Metroid": (0, 0)})
        others = storage.other_games(app["id"])
        self.assertEqual([(g["name"], g["seconds"]) for g in others], [("Metroid", 3600)])
        storage.join_app(app["id"], others[0]["target"])
        self.assertEqual(self.seconds(), {"Metroid": (3600, 3600)})
        self.assertEqual(storage.other_games(app["id"]), [])

    def test_log_finds_the_right_game(self):
        def line(name, start, seconds, app_id=""):
            return "2026-01-10 12:00:00,000 - INFO - " + log_recovery.format_session_log(
                name, "C:/m.exe", start, start + timedelta(seconds=seconds), seconds, app_id) + "\n"
        day = timedelta(days=1)
        first = storage.add_app("Mario", "C:/m.exe", "")["id"]
        storage.record_session(first, "Mario", "C:/m.exe", NOON, NOON + timedelta(seconds=100), 100)
        storage.apply_time_deltas({first: 100})
        second = storage.start_separate(first, "B")["id"]
        storage.rename_app(first, "Mario 1")
        old = storage.add_app("Joined", "C:/j.exe", "")["id"]
        storage.join_app(old, first)
        log = os.path.join(_home.name, "ids.log")
        with open(log, "w", encoding="utf-8") as f:
            f.write(line("Mario", NOON, 100))                  # before ids, with the old name
            f.write(line("Mario", NOON + day, 50, second))
            f.write(line("Joined", NOON + 2 * day, 30, old))   # an id that was joined
        for _ in range(2):
            storage.upsert_sessions_bulk(log_recovery.extract_sessions_from_log(log)["sessions"])
            self.assertEqual({k: v[1] for k, v in self.seconds().items()}, {"Mario 1": 130, "Mario · B": 50})
        found = {a["title"]: a["total_time_seconds"] for a in log_recovery.scan_log_file(log)["apps"]}
        self.assertEqual(found, {"Mario 1": 130, "Mario · B": 50})

    def test_sessions_without_id_are_linked_once(self):
        storage.save_sessions([session(NOON, NOON + timedelta(hours=1), 3600, name="mario")])
        first = storage.add_app("Mario", "C:/m.exe", "")
        self.assertEqual(first["total_time_seconds"], 3600)
        storage.start_separate(first["id"], "B")
        self.assertEqual(self.seconds(), {"Mario": (3600, 3600), "Mario · B": (0, 0)})

    def test_discs_are_one_game(self):
        for name, expected in (
                ("FF VII (Disc 1)", "FF VII"), ("アコンカグア (DISC 2)", "アコンカグア"),
                ("X [Disc 1 of 2 - Empress Disc]", "X"), ("X [ディスク1/2]", "X"), ("X (Disco 3)", "X"),
                ("X (Disc 1) (Premium)", "X (Premium)"), ("X (Bonus Disc)", "X (Bonus Disc)"),
                ("Kiosk Demo Disc 2", "Kiosk Demo Disc 2"), ("(Disc 1)", "(Disc 1)")):
            self.assertEqual(storage.without_disc(name), expected)
        self.add(kind='duckstation')
        self.play(31, "FF VII (Disc 1)")
        self.play(30, "FF VII (Disc 2)")
        self.assertEqual(self.seconds(), {"FF VII": (60, 60)})
        self.assertEqual(len(storage.load_sessions()), 1)

    def test_discs_from_older_versions_are_joined(self):
        def entry(name, disc, seconds):
            app = storage._new_app(name, "", "")
            app.update(total_time_seconds=seconds, game_keys=[f"duckstation:title:ff vii (disc {disc})"],
                       emulator="DuckStation", emulator_kind="duckstation")
            return app
        for names, expected in ((("FF VII (Disc 1)", "FF VII (Disc 2)"), {"FF VII": (30, 30)}),
                                (("My FF", "FF VII (Disc 2)"), {"My FF": (30, 30)}),
                                (("FF VII (Disc 1)", "My FF"), {"My FF": (30, 30)}),
                                (("One", "Two"), {"One": (10, 10), "Two": (20, 20)})):
            apps = [entry(names[0], 1, 10), entry(names[1], 2, 20)]
            storage.save_apps(apps)
            storage.save_sessions([])
            for i, a in enumerate(apps):
                start = NOON + timedelta(days=i)
                storage.record_session(a["id"], a["name"], "", start, start + timedelta(hours=1),
                                       a["total_time_seconds"])
            storage.unify_discs()
            storage.unify_discs()
            self.assertEqual(self.seconds(), expected)
            self.assertEqual(sum(not a.get("paused") for a in storage.load_apps()), 1)

    def test_data_from_1_3_0_keeps_every_second(self):
        a, b = storage._new_app("Mario", "C:/a.exe", ""), storage._new_app("Gone", "C:/b.exe", "")
        storage.save_apps([a])
        storage._save_removed([b])
        rows = [dict(session(NOON + timedelta(days=i), NOON + timedelta(days=i, hours=1), 60, name=n), app_id=x)
                for i, (n, x) in enumerate((("mario", ""), ("Mario", a["id"]), ("Gone", ""), ("Old", "lost")))]
        storage.save_sessions(rows)
        self.assertEqual([s["app_id"] for s in storage.load_sessions()], [a["id"], a["id"], b["id"], "lost"])
        self.assertEqual(storage.add_app("gone", "C:/b.exe", "")["id"], b["id"])
        self.assertEqual(self.seconds()["gone"], (60, 60))


class SteamTest(BaseTest):
    DIR = "D:/Steam/steamapps/common/Volley"
    EXE = "D:/Steam/steamapps/common/Volley/game.exe"

    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.running = set()
        self.exes = ["C:/Steam/steam.exe"]
        self.games = {
            1: steam.SteamApp(1, "just volleyball", True, self.DIR, ""),
            2: steam.SteamApp(2, "Blender", False, "D:/Steam/steamapps/common/Blender", ""),
        }
        for target, name, value in (
                (steam, 'running_app_ids', lambda: set(self.running)),
                (steam, 'current_app_id', lambda: max(self.running, default=0)),
                (steam, 'find_app', lambda i: self.games.get(i)),
                (tracker_mod, 'STEAM_SCAN_SECONDS', 0), (tracker_mod, 'setup_logging', lambda: None)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tracker = tracker_mod.TrackerThread()
        self.tracker._list_processes = lambda: [
            {'name': os.path.basename(e), 'exe': e, 'pid': i, 'started': 1.0} for i, e in enumerate(self.exes)]
        self.detected = []
        self.tracker.game_detected.connect(lambda name, created: self.detected.append((name, created)))
        self.enable(True)

    def enable(self, value):
        discord_rpc.save_settings({"discord_rpc_enabled": False, "steam_enabled": value})
        self.tracker.reload_apps()

    def play(self, seconds, *ids):
        self.running = set(ids)
        for _ in range(seconds):
            self.tracker._tick(self.now, NOON + timedelta(seconds=self.now - 1000))
            self.now += 1

    def seconds(self):
        self.tracker.flush_now()
        sums = {}
        for s in storage.load_sessions():
            sums[s["app_id"]] = sums.get(s["app_id"], 0) + s["duration_seconds"]
        return {a["name"]: (a["total_time_seconds"], sums.get(a["id"], 0)) for a in storage.load_apps()}

    def test_games_are_counted_only_when_enabled(self):
        self.enable(False)
        self.play(20, 1)
        self.assertEqual(self.seconds(), {})
        self.assertIsNone(self.tracker.get_steam_status())
        self.enable(True)
        self.play(31, 1)
        self.assertEqual(self.tracker.get_steam_status(), ["just volleyball"])
        self.play(10)
        self.play(11, 1)
        self.assertEqual(self.seconds(), {"just volleyball": (40, 40)})
        self.assertEqual(self.detected, [("just volleyball", True), ("just volleyball", False)])
        self.exes = []  # Steam was closed, or crashed leaving its marks behind
        self.play(20, 1)
        self.assertEqual(self.seconds(), {"just volleyball": (40, 40)})

    def test_game_added_by_exe_is_not_counted_twice(self):
        app = storage.add_app("Volley", self.EXE, "")
        self.exes.append(self.EXE)
        self.play(31, 1)
        self.assertEqual(self.seconds(), {"Volley": (30, 30)})
        self.exes = [self.exes[0], "D:/Steam/steamapps/common/Volley/other.exe"]  # e.g. a launcher
        self.play(11, 1)
        self.assertEqual(self.seconds(), {"Volley": (41, 41)})  # the session goes on
        self.assertEqual(storage.load_apps()[0]["id"], app["id"])

    def test_history_with_the_same_name_comes_back(self):
        storage.save_sessions([session(NOON - timedelta(days=3), NOON - timedelta(days=2), 97, name="just volleyball")])
        self.play(11, 1)
        self.assertEqual(self.seconds(), {"just volleyball": (107, 107)})

    def test_programs_are_ignored_but_counted(self):
        self.play(31, 1, 2)
        self.assertEqual(self.seconds(), {"just volleyball": (30, 30), "Blender": (30, 30)})
        ignored = {a["name"]: bool(a.get("ignored")) for a in storage.load_apps()}
        self.assertEqual(ignored, {"just volleyball": False, "Blender": True})
        self.assertEqual(sorted(self.detected), [("Blender", False), ("just volleyball", True)])
        self.assertEqual(self.tracker.get_steam_status(), ["just volleyball", "Blender (ignorado)"])

    def test_ignoring_while_running_keeps_counting(self):
        self.play(11, 1)
        app_id = storage.load_apps()[0]["id"]
        for value in (True, False):
            self.tracker.flush_now()
            storage.set_ignored(app_id, value)
            self.tracker.reload_apps()
            self.play(10, 1)
        self.assertEqual(self.seconds(), {"just volleyball": (30, 30)})
        self.assertEqual(len(storage.load_sessions()), 1)

    def test_ignored_game_is_not_shown_on_discord(self):
        with mock.patch.object(self.tracker.discord_rpc, 'update_activity') as shown:
            self.play(5, 2)
            shown.assert_not_called()
            self.play(5, 1, 2)
            self.assertEqual({c.kwargs["app_name"] for c in shown.call_args_list}, {"just volleyball"})

    def test_unknown_ids_and_emulators_are_left_out(self):
        self.play(10, 99)
        storage.add_emulator("RetroArch", "retroarch", self.EXE, "")
        self.exes.append(self.EXE)
        self.tracker.reload_apps()
        with mock.patch.object(tracker_mod, 'window_titles', lambda pids: {}):
            self.play(10, 1)
        self.assertEqual(self.seconds(), {})

    def test_joining_with_an_ignored_game_keeps_it_visible(self):
        self.play(11, 2)
        blender = storage.load_apps()[0]["id"]
        app = storage.add_app("Mine", "C:/mine.exe", "")
        storage.join_app(app["id"], blender)
        self.assertEqual([(a["name"], bool(a.get("ignored"))) for a in storage.load_apps()], [("Blender", False)])


class SteamFilesTest(unittest.TestCase):
    """Small copies of the files that Steam writes."""
    KEYS = ("appinfo", "common", "name", "type")

    def info(self, name, kind):
        def key(i):
            return struct.pack('<I', i)
        text = (b'\x01' + key(2) + name.encode() + b'\0' + b'\x01' + key(3) + kind.encode() + b'\0')
        return b'\0' + key(0) + b'\0' + key(1) + text + b'\x08\x08\x08'

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.steam = folder.name
        patcher = mock.patch.object(steam, 'steam_path', lambda: self.steam)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, path, data):
        path = os.path.join(self.steam, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(data)
        return path

    def bucket(self, apps):
        names = b''.join(k.encode() + b'\0' for k in self.KEYS)
        index, blob = b'', b''
        for app_id, (name, kind, extra) in apps.items():
            data = bytes(20) + self.info(name, kind)
            index += struct.pack('<3I', app_id, len(blob), len(data)) + b'\x07' * (68 + extra)
            blob += data
        return struct.pack('<9I', 0x0756442A, 1, 0, 256, len(apps), len(index), len(self.KEYS),
                           len(names), len(blob)) + bytes(8) + index + names + blob

    def test_types_and_manifests(self):
        self.write('appcache/appinfo/appinfo_00.vdf', b'broken')
        self.write('appcache/appinfo/appinfo_01.vdf', self.bucket({
            5: ("Game (Disc 1)", "game", 0), 6: ("Editor", "Application", 2), 7: ("Show", "Demo", 0)}))
        manifest = '"AppState" { "appid" "8" "name" "Only \\"Installed\\"" "installdir" "Some Dir" }'
        path = self.write('steamapps/appmanifest_8.acf', manifest.encode())
        found = {i: steam.find_app(i) for i in (5, 6, 7, 8, 9)}
        self.assertEqual({i: a and (a.name, a.is_game) for i, a in found.items()}, {
            5: ("Game", True), 6: ("Editor", False), 7: ("Show", True), 8: ('Only "Installed"', True), 9: None})
        exe = os.path.join(os.path.dirname(path), 'common', 'some dir', 'bin', 'a.exe')
        self.assertEqual(os.path.normcase(found[8].install_dir), os.path.normcase(exe[:-len('/bin/a.exe')]))
        self.assertEqual(steam.app_id_of_exe(exe), 8)
        self.assertIsNone(steam.app_id_of_exe("C:/other/a.exe"))

    def test_single_file_of_older_steam(self):
        entries = b''
        for app_id, name in ((5, "First"), (6, "Second")):
            data = bytes(60) + self.info(name, "game")
            entries += struct.pack('<2I', app_id, len(data)) + data
        names = struct.pack('<I', len(self.KEYS)) + b''.join(k.encode() + b'\0' for k in self.KEYS)
        self.write('appcache/appinfo.vdf', struct.pack('<IIq', 0x07564429, 1, 20 + len(entries))
                   + entries + bytes(4) + names)
        self.assertEqual(steam.find_app(6).name, "Second")
        self.assertIsNone(steam.find_app(7))


class RenameTest(BaseTest):
    def setUp(self):
        super().setUp()
        from src.ui import main_window
        self.ui = main_window
        self.window = mock.Mock()
        self.mario = storage.add_app("Mario", "C:/m.exe", "")
        self.zelda = storage.add_app("Zelda", "C:/z.exe", "")
        storage.save_sessions([session(NOON, NOON + timedelta(hours=1), 3600, name="Metroid")])

    def rename(self, reply, *typed):
        answers = [(text, True) for text in typed] + [("", False)]
        box = self.ui.QMessageBox
        with mock.patch.object(self.ui.QInputDialog, 'getText', side_effect=answers), \
                mock.patch.object(box, 'question', return_value=getattr(box, reply)) as question:
            self.ui.MainWindow.rename_handler(self.window, self.mario["id"], "Mario")
        return question.call_count, [c.args[1] for c in self.window.tracker.rename_game.call_args_list]

    def test_a_name_in_use_needs_confirmation(self):
        self.assertEqual(self.rename('No', " zelda ", "METROID"), (2, []))
        self.assertEqual(self.rename('No', "Zelda", "Super Mario"), (1, ["Super Mario"]))
        self.window.label_handler.assert_not_called()
        self.assertEqual(self.rename('Yes', "Zelda"), (1, ["Super Mario", "Zelda"]))
        self.window.label_handler.assert_called_once()

    def test_changing_only_the_case_is_allowed(self):
        self.assertEqual(self.rename('No', "MARIO"), (0, ["MARIO"]))

    def test_joining_needs_confirmation(self):
        box = self.ui.QMessageBox
        for reply, expected in ((box.No, 0), (box.Yes, 1)):
            with mock.patch.object(self.ui.QInputDialog, 'getItem', return_value=("Zelda  (0h 0m)", True)) as choose, \
                    mock.patch.object(box, 'question', return_value=reply):
                self.ui.MainWindow.join_handler(self.window, self.mario["id"], "Mario")
            self.assertEqual(choose.call_args.args[3], ["Metroid  (1h 0m)", "Zelda  (0h 0m)"])
            self.assertEqual(self.window._join.call_count, expected)
        self.assertEqual(self.window._join.call_args.args, (self.mario["id"], self.zelda["id"]))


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
