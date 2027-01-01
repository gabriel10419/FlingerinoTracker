"""
Finds out which game an emulator is running.

Most emulators write the game in the window title. The formats below were taken from
their source code. When the title does not name the game, the file the emulator was
started with, or has open, is used instead.
"""
import json
import logging
import os
import re
from collections import namedtuple

import psutil
import win32con
import win32gui
import win32process

from src.data.names import normalize_title as _normalize, without_disc

Game = namedtuple('Game', 'key name')

NO_GAME = 'no game'      # the emulator is open, but no game is running
UNKNOWN = 'unknown'      # a game is running, but the title does not say which one
UNSURE = 'unsure'        # the title does not tell if a game is running
KEEP = 'keep'            # temporary title; whatever was running still is

SWITCH_SECONDS = 5       # ignore titles that only flash while a game loads
UNKNOWN_SECONDS = 60     # an unnamed game must run this long to get its own entry
FILE_CHECK_SECONDS = 10

# exe name -> (kind, display name). The kind keeps the identity of a game when the
# emulator is updated or moved to another folder.
_KINDS = (
    (r'dolphin', 'dolphin', 'Dolphin'),
    (r'azahar|citra|lime3ds', 'citra', 'Azahar/Citra'),
    (r'duckstation', 'duckstation', 'DuckStation'),
    (r'pcsx2', 'pcsx2', 'PCSX2'),
    (r'flycast', 'flycast', 'Flycast'),
    (r'mgba', 'mgba', 'mGBA'),
    (r'ppsspp', 'ppsspp', 'PPSSPP'),
    (r'rpcs3', 'rpcs3', 'RPCS3'),
    (r'snes9x', 'snes9x', 'Snes9x'),
    (r'xenia', 'xenia', 'Xenia'),
    (r'^cemu', 'cemu', 'Cemu'),
    (r'melonds', 'melonds', 'melonDS'),
    (r'retroarch', 'retroarch', 'RetroArch'),
    (r'vita3k', 'vita3k', 'Vita3K'),
    (r'shadps4', 'shadps4', 'shadPS4'),
    (r'project64', 'project64', 'Project64'),
    (r'ryujinx', 'ryujinx', 'Ryujinx'),
    (r'^zsnes', 'zsnesw', 'ZSNES'),
    (r'^phoenixemu', 'phoenixemuproject', 'Phoenix'),
)

_ROM_EXTENSIONS = frozenset((
    '.iso .gcm .gcz .rvz .wbfs .wia .wad .ciso .cso .zso .chd .cue .gdi .cdi .pbp .mds .nrg .nsp .xci '
    '.nes .fds .sfc .smc .gb .gbc .gba .nds .3ds .cci .cia .cxi .n64 .z64 .v64 .md .smd .gen '
    '.j64 .jag .col .32x .sms .gg .pce .ws .wsc .ngc .a26 .a78 .lnx .wua .wud .wux .rpx .xex .zar .m3u'
).split())
# Too common to trust as an open file, but meaningful when passed to the emulator
_ARGUMENT_EXTENSIONS = _ROM_EXTENSIONS | {'.bin', '.zip', '.7z', '.elf', '.dol', '.img'}


def emulator_kind(exe_path):
    """Return (kind, display name) for an emulator executable."""
    stem = os.path.splitext(os.path.basename((exe_path or "").replace('/', '\\')))[0]
    for pattern, kind, name in _KINDS:
        if re.search(pattern, stem, re.IGNORECASE):
            return kind, name
    return stem.lower(), stem


def is_known_emulator(exe_path):
    return any(emulator_kind(exe_path) == (kind, name) for _, kind, name in _KINDS)


def _by_title(name):
    name = without_disc(re.sub(r'\s+', ' ', name).strip())
    return Game('title:' + _normalize(name), name) if name else UNKNOWN


def _by_id(game_id, name):
    return Game('id:' + game_id.upper(), without_disc(name.strip()) or game_id)


def _clean_file_name(stem):
    """'Game (USA) (Disc 1) [!]' and its other discs are the same game: 'Game'."""
    return re.sub(r'\s*[(\[][^)\]]*[)\]]', '', stem).strip(' -_') or stem


def game_from_file(path):
    name = _clean_file_name(os.path.splitext(os.path.basename(path.replace('/', '\\')))[0])
    return Game('file:' + _normalize(name), name)


# ---- Title formats ----

def _dolphin(title):
    # Dolphin 2412 | JIT64 DC | Vulkan | HLE | Super Mario Galaxy (RMGE01)
    parts = title.split(' | ')
    if len(parts) < 4:
        return NO_GAME
    if len(parts) == 4:
        return UNKNOWN  # "Show Active Title in Window Title" is off
    name = ' | '.join(parts[4:])
    match = re.match(r'(.*) \(([A-Z0-9]{4,})\)$', name)
    if match:
        return _by_id(match.group(2), match.group(1))
    return _by_id(name, name) if re.fullmatch(r'[A-Z0-9]{6}', name) else _by_title(name)


def _citra(title):
    # Azahar 2123.1 | Game [| Primary Window]
    parts = title.split(' | ')
    return _by_title(parts[1]) if len(parts) > 1 else NO_GAME


def _only_title(emulator):
    # The whole title is the name of the game; without a game it is the emulator's
    def parse(title):
        return NO_GAME if emulator in title.lower() else _by_title(title)
    return parse


def _flycast(title):
    # Flycast - Game
    if title == 'Flycast - mouse capture':
        return KEEP
    match = re.match(r'Flycast -\s*(.*)$', title)
    return _by_title(match.group(1)) if match else NO_GAME


def _mgba(title):
    # mGBA - Game (60 fps) - 0.10.3
    parts = title.split(' - ')
    if len(parts) < 3:
        return NO_GAME
    name = re.sub(r'\s*\([\d.,]+ fps\)$', '', ' - '.join(parts[1:-1]))
    return _by_title(re.sub(r'\s+-\s+Player \d+ of \d+.*$', '', name))


def _ppsspp(title):
    # PPSSPP v1.18 - ULUS10041 : Game
    match = re.search(r'\b([A-Z]{4}\d{5}) : (.*?)(?: \(instance: \d+\))?$', title)
    if match:
        return _by_id(match.group(1), match.group(2))
    match = re.match(r'PPSSPP[^-]* - (.+)$', title)
    return _by_title(match.group(1)) if match else NO_GAME


def _rpcs3(title):
    # FPS: 60.00 | Vulkan | 0.0.35 | Game [BLUS30000]   (the format can be customized)
    match = re.search(r'\[([A-Z]{4}\d{5})\]', title)
    if match:
        return _by_id(match.group(1), title[:match.start()].split(' | ')[-1])
    return UNKNOWN if title.startswith('FPS:') else NO_GAME


def _snes9x(title):
    # game file - Snes9x 1.63
    match = re.match(r'(.+) - Snes9x\b', title)
    return game_from_file(match.group(1) + '.sfc') if match else NO_GAME


def _xenia(title):
    # xenia-canary (...) | [4D5307E6 v1.0] Game <Vulkan> | 30.00 FPS
    match = re.search(r'\| \[([0-9A-F]{8})(?: v[^\]]*)?\]\s*([^<|]*)', title)
    if not match:
        return NO_GAME
    game_id, name = match.group(1), match.group(2).strip()
    return _by_title(name) if game_id == '00000000' else _by_id(game_id, name)


def _cemu(title):
    # Cemu 2.6 - FPS: 60.00 [Vulkan] [NVIDIA GPU] [TitleId: 00050000-101c9400] Game [EU v208]
    match = re.search(
        r'\[TitleId: ([0-9a-f]{8}-[0-9a-f]{8})\](?: \[Online[^\]]*\])?\s*(.*?)\s*(?:\[[^\]]*\]\s*)?$',
        title, re.IGNORECASE)
    return _by_id(match.group(1), match.group(2)) if match else NO_GAME


def _melonds(title):
    # [60/60] melonDS 1.0   (never names the game)
    return UNKNOWN if re.search(r'\[\d+/\d+\] melonDS', title) else NO_GAME


def _retroarch(title):
    # RetroArch Core Name 1.2   (names the core, not the game)
    return UNKNOWN if re.match(r'RetroArch\s+\S', title) else NO_GAME


def _vita3k(title):
    # Vita3K ... | Game (PCSE00000) | Vulkan | ...
    match = re.search(r'([^|]*)\(([A-Z]{4}\d{5})\)', title)
    return _by_id(match.group(2), match.group(1)) if match else NO_GAME


def _shadps4(title):
    # shadPS4 v0.9.0 | CUSA00000 - Game <01.00>
    match = re.search(r'\| ([A-Z]{4}\d{5}) - (.*?)(?: <[^>]*>)?$', title)
    return _by_id(match.group(1), match.group(2)) if match else NO_GAME


def _project64(title):
    # Game - Project64 3.0
    match = re.match(r'(.+) - Project64', title)
    return _by_title(match.group(1)) if match else NO_GAME


def _ryujinx(title):
    # Ryujinx 1.2 - Game v1.0.0 (0100000000010000) (64-bit)
    # With its own title bar, each part is in a line: Ryujinx 1.2\nGame\nv1.0.0\n(0100...) (64-bit)
    lines = [line.strip() for line in title.splitlines()]
    if len(lines) > 1:
        title = f"{lines[0]} - {' '.join(line for line in lines[1:] if line)}"
    match = re.search(r' - (.+?)(?: v[\d.]+)? \(([0-9A-F]{16})\)', title, re.IGNORECASE)
    return _by_id(match.group(2), match.group(1)) if match else NO_GAME


_PARSERS = {
    'dolphin': _dolphin, 'citra': _citra, 'duckstation': _only_title('duckstation'),
    'pcsx2': _only_title('pcsx2'), 'flycast': _flycast, 'mgba': _mgba, 'ppsspp': _ppsspp,
    'rpcs3': _rpcs3, 'snes9x': _snes9x, 'xenia': _xenia, 'cemu': _cemu, 'melonds': _melonds,
    'retroarch': _retroarch, 'vita3k': _vita3k, 'shadps4': _shadps4, 'project64': _project64,
    'ryujinx': _ryujinx,
    # The title is always the same; see _FILE_SOURCES
    'zsnesw': lambda title: UNKNOWN, 'phoenixemuproject': lambda title: UNKNOWN,
}

_NOISE = re.compile(
    r'^(v?\d[\w.\-]*|[\d.,]+ ?(fps|%|ms|vps).*|(fps|speed|vps)\b.*|vulkan|opengl|direct3d.*|d3d\d+.*|'
    r'metal|software|nvidia.*|amd.*|intel.*|x64|x86|64-bit|32-bit|paused|running|no game.*)$',
    re.IGNORECASE)
_OTHER_WINDOWS = re.compile(
    r'\b(settings?|preferences|log|debugger|configura\w*|op[cç][oõ]es|cheats)\b|cmd\.exe', re.IGNORECASE)


def _generic(kind, title):
    """Best guess for other emulators: the part that is not the emulator or a number."""
    token = re.split(r'[\s\-_.\d]', kind)[0]
    token = token if len(token) > 2 else kind
    separator = next((s for s in (' | ', ' - ', ' – ', ' — ') if s in title), None)
    parts = [p.strip() for p in title.split(separator)] if separator else [title.strip()]
    parts = [p for p in parts if p and token not in p.lower() and p.lower() not in kind and not _NOISE.match(p)]
    if not parts:
        return UNSURE
    name = parts[0] if separator == ' | ' else (separator or ' ').join(parts)
    return _by_title(re.sub(r'\s*\((64|32)-bit\)|\s*[\[(][\d.,]+ ?fps[\])]', '', name, flags=re.IGNORECASE))


def parse_titles(kind, titles):
    """Look for the game in the window titles of one emulator (largest window first)."""
    parser = _PARSERS.get(kind)
    if parser is None or kind in ('duckstation', 'pcsx2'):
        # Here any text would be taken for a game
        titles = [t for t in titles if not _OTHER_WINDOWS.search(t)]
    results = [parser(t) if parser else _generic(kind, t) for t in titles]
    for state in results:
        if isinstance(state, Game):
            return state
    return next((s for s in (KEEP, UNKNOWN, NO_GAME) if s in results), UNSURE)


# ---- Reading the running emulator ----

def window_titles(pids):
    """Map each pid to the titles of its main windows, largest first (dialogs excluded)."""
    found = {}

    def visit(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd) or win32gui.GetWindow(hwnd, win32con.GW_OWNER):
                return
            pid = win32process.GetWindowThreadProcessId(hwnd)[1]
            title = win32gui.GetWindowText(hwnd).strip() if pid in pids else ""
            if title:
                left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                found.setdefault(pid, []).append(((right - left) * (bottom - top), title))
        except win32gui.error:
            pass  # the window was closed meanwhile

    win32gui.EnumWindows(visit, None)
    return {pid: [t for _, t in sorted(items, reverse=True)] for pid, items in found.items()}


def _retroarch_game(process):
    """RetroArch puts the game it has just loaded at the top of its history."""
    try:
        path = os.path.join(os.path.dirname(process.exe()), 'content_history.lpl')
        if os.path.getmtime(path) < process.create_time():
            return None  # nothing was loaded by this process
        with open(path, 'r', encoding='utf-8') as f:
            item = json.load(f)['items'][0]
        game = game_from_file(item['path'].split('#')[-1])
        label = (item.get('label') or "").strip()
        return Game(game.key, _clean_file_name(label) if label else game.name)
    except (OSError, ValueError, LookupError, TypeError, AttributeError):
        return None


def _zsnes_game(process):
    """ZSNES writes rominfo.txt when it loads a game, unless that option is off."""
    folder = os.path.dirname(process.exe())
    try:
        path = os.path.join(folder, 'rominfo.txt')
        if os.path.getmtime(path) >= process.create_time():
            with open(path, 'r', encoding='mbcs', errors='replace') as f:
                match = re.search(r'^File: (.+?)\s+Header:', f.read(), re.MULTILINE)
            if match:
                return game_from_file(match.group(1))
        with open(os.path.join(folder, 'zsnesw.cfg'), 'r', encoding='mbcs', errors='replace') as f:
            return NO_GAME if re.search(r'^RomInfo=1', f.read(), re.MULTILINE) else None
    except OSError:
        return None


def _phoenix_game(process):
    """Phoenix keeps the disc image open while the console is turned on."""
    names = [f.path for f in process.open_files()]
    for path in names:
        if os.path.splitext(path)[1].lower() in _ROM_EXTENSIONS:
            return game_from_file(path)
    # The memory of the console is open too, even if the game is not
    return None if any(p.lower().endswith('nvram.ram') for p in names) else NO_GAME


_FILE_SOURCES = {'retroarch': _retroarch_game, 'zsnesw': _zsnes_game, 'phoenixemuproject': _phoenix_game}


def game_from_process(pid, kind):
    """Identify the game by the files of the emulator. Returns a Game, NO_GAME or None."""
    try:
        process = psutil.Process(pid)
        find = _FILE_SOURCES.get(kind)
        game = find(process) if find else None
        if game:
            return game
        for argument in process.cmdline()[1:]:
            if os.path.splitext(argument)[1].lower() in _ARGUMENT_EXTENSIONS:
                return game_from_file(argument)
        for item in process.open_files():
            if os.path.splitext(item.path)[1].lower() in _ROM_EXTENSIONS:
                return game_from_file(item.path)
    except (psutil.Error, OSError):
        pass
    return None


class EmulatorWatcher:
    """Follows one running emulator and decides when the game has really changed."""

    def __init__(self, kind, pid):
        self.kind = kind
        self.pid = pid
        self.titles = []
        self.current = NO_GAME      # Game, UNKNOWN or NO_GAME
        self.app_id = None          # tracked entry of the current game
        self._candidate = None
        self._candidate_since = None
        self._candidate_seconds = 0
        self._names_games = False   # this emulator has shown a game in its title
        self._file_check = None     # [state, age in seconds, result]

    def _from_file(self, state, elapsed):
        check = self._file_check
        if check is not None:
            check[1] += elapsed
            if check[0] == state and check[1] < FILE_CHECK_SECONDS:
                return check[2]
        result = game_from_process(self.pid, self.kind)
        self._file_check = [state, 0, result]
        return result

    def _observe(self, elapsed):
        if not self.titles:  # still starting, or hidden for a moment
            return KEEP
        state = parse_titles(self.kind, self.titles)
        if isinstance(state, Game):
            self._names_games = True
            return state
        if state in (NO_GAME, KEEP):
            return state
        if state == UNSURE and self._names_games:
            return NO_GAME  # it names its games, so this is just its menu
        return self._from_file(state, elapsed) or UNKNOWN

    def update(self, titles, elapsed, now):
        """
        Process one tick. Returns None, or (since, seconds) when the current game has
        changed; seconds is the time it ran before being recognized.
        """
        self.titles = titles
        seen = self._observe(elapsed)
        if seen == KEEP or _identity(seen) == _identity(self.current):
            self._candidate = None
            return None
        if _identity(self._candidate) != _identity(seen):
            self._candidate, self._candidate_since, self._candidate_seconds = seen, now, 0
            return None
        self._candidate_seconds += elapsed
        if self._candidate_seconds < (UNKNOWN_SECONDS if seen == UNKNOWN else SWITCH_SECONDS):
            return None
        was_idle = self.current == NO_GAME
        self.current, self._candidate, self.app_id = seen, None, None
        # Helps to add support for emulators with other title formats
        logging.info("Emulator %s: %s, windows: %s", self.kind, seen, titles)
        # The previous game was still being counted until now, so only credit idle time
        return self._candidate_since, self._candidate_seconds if was_idle else 0


def _identity(state):
    return state.key if isinstance(state, Game) else state
