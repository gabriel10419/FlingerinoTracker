"""
Finds out which Steam game is running, using only what Steam itself writes to the
registry and to its own folder. The game's process is never opened or read.
"""
import glob
import logging
import mmap
import os
import re
import struct
import winreg
from collections import namedtuple

from PIL import Image

from src.data.names import without_disc

# is_game is False for programs, tools, soundtracks etc. install_dir may be ""
SteamApp = namedtuple('SteamApp', 'app_id name is_game install_dir icon')

_REGISTRY = r'Software\Valve\Steam'
_GAME_TYPES = {'game', 'demo', 'beta', 'mod'}


def steam_path():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _REGISTRY) as key:
            path = os.path.normpath(winreg.QueryValueEx(key, 'SteamPath')[0])
        return path if os.path.isdir(path) else ""
    except OSError:
        return ""


def current_app_id():
    """The app that Steam considers in use, or 0."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _REGISTRY) as key:
            return winreg.QueryValueEx(key, 'RunningAppID')[0]
    except OSError:
        return 0


def running_app_ids():
    """Ids that Steam marks as running. Only meaningful while Steam is open."""
    current = current_app_id()
    if not current:
        return set()
    found = {current}
    try:
        # RunningAppID has one id only; each app also has its own mark
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _REGISTRY + r'\Apps') as apps:
            for index in range(winreg.QueryInfoKey(apps)[0]):
                name = winreg.EnumKey(apps, index)
                try:
                    with winreg.OpenKey(apps, name) as app:
                        if winreg.QueryValueEx(app, 'Running')[0] == 1:
                            found.add(int(name))
                except (OSError, ValueError):
                    continue
    except OSError:
        pass
    return found


# ---- appcache: name and type of every app that Steam knows ----

def _read_object(data, pos, keys):
    """Read a binary KeyValues object. Returns (dict, position after it)."""
    result = {}
    while True:
        kind = data[pos]
        pos += 1
        if kind == 8:
            return result, pos
        key = keys[struct.unpack_from('<I', data, pos)[0]]
        pos += 4
        if kind == 0:
            result[key], pos = _read_object(data, pos, keys)
        elif kind == 1:
            end = data.find(b'\0', pos)
            result[key], pos = data[pos:end].decode('utf-8', 'replace'), end + 1
        elif kind == 2:
            result[key], pos = struct.unpack_from('<i', data, pos)[0], pos + 4
        elif kind == 7:
            result[key], pos = struct.unpack_from('<Q', data, pos)[0], pos + 8
        else:
            raise ValueError(f"Unknown value type {kind}")


def _keys(blob):
    return [k.decode('utf-8', 'replace') for k in blob.split(b'\0')]


def _find_in_bucket(data, app_id):
    """appinfo/appinfo_XX.vdf: header, index, names of the keys and then the apps."""
    header = struct.unpack_from('<9I', data)
    if header[0] != 0x0756442A:
        raise ValueError("Unknown appinfo format")
    count, index_size, keys_size = header[4], header[5], header[7]
    pos, index_end, expected = 44, 44 + index_size, 0
    for _ in range(count):
        # Entries have 80 bytes and sometimes a few more. The data of each app starts
        # where the previous one ended, which tells where the next entry is.
        while struct.unpack_from('<I', data, pos + 4)[0] != expected:
            pos += 1
            if pos + 12 > index_end:
                raise ValueError("Invalid appinfo index")
        found, offset, size = struct.unpack_from('<3I', data, pos)
        if found == app_id:
            keys = _keys(data[index_end:index_end + keys_size])
            return _read_object(data, index_end + keys_size + offset + 20, keys)[0]
        pos, expected = pos + 80, offset + size
    return None


def _find_in_single_file(data, app_id):
    """appinfo.vdf, used by Steam before the file was split."""
    magic, _, keys_at = struct.unpack_from('<IIq', data)
    if magic != 0x07564429:
        raise ValueError("Unknown appinfo format")
    pos = 16
    while pos < keys_at:
        found, size = struct.unpack_from('<II', data, pos)
        if not found:
            break
        if found == app_id:
            return _read_object(data, pos + 68, _keys(data[keys_at + 4:]))[0]
        pos += 8 + size
    return None


def _app_details(steam, app_id):
    """Return the 'common' section (name, type, icons) of an app, or {}."""
    cache = os.path.join(steam, 'appcache')
    sources = [(p, _find_in_bucket) for p in glob.glob(os.path.join(cache, 'appinfo', '*.vdf'))]
    sources.append((os.path.join(cache, 'appinfo.vdf'), _find_in_single_file))
    for path, find in sources:
        try:
            with open(path, 'rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
                info = find(data, app_id)
        except (OSError, ValueError, LookupError, struct.error):
            continue  # missing, being written by Steam, or a newer format
        if info is not None:
            common = info.get('appinfo', info).get('common')
            if isinstance(common, dict):
                return common
    return {}


# ---- Installed games ----

def _text_value(text, key):
    match = re.search(rf'"{key}"\s+"((?:[^"\\]|\\.)*)"', text, re.IGNORECASE)
    return re.sub(r'\\(.)', r'\1', match.group(1)) if match else ""


def _read_text(path):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            return f.read()
    except OSError:
        return ""


def _manifest(steam, app_id):
    """Return (name, install dir) of an installed app, or ("", "")."""
    libraries = re.findall(r'"path"\s+"([^"]+)"',
                           _read_text(os.path.join(steam, 'steamapps', 'libraryfolders.vdf')))
    for library in [steam] + [p.replace('\\\\', '\\') for p in libraries]:
        folder = os.path.join(library, 'steamapps')
        text = _read_text(os.path.join(folder, f'appmanifest_{app_id}.acf'))
        install = _text_value(text, 'installdir')
        if install:
            return _text_value(text, 'name'), os.path.join(folder, 'common', install)
    return "", ""


def _find_icon(steam, app_id, details):
    images = os.path.join(steam, 'appcache', 'librarycache', str(app_id))
    candidates = [os.path.join(steam, 'steam', 'games', f"{details.get('clienticon')}.ico")]
    candidates += glob.glob(os.path.join(images, '**', 'library_capsule.jpg'), recursive=True)
    candidates += [os.path.join(images, f"{details.get('icon')}.jpg")]
    return next((c for c in candidates if os.path.isfile(c)), "")


def find_app(app_id):
    """Return a SteamApp, or None if Steam has no data about this id (e.g. a shortcut)."""
    steam = steam_path()
    if not steam:
        return None
    details = _app_details(steam, app_id)
    installed_name, install_dir = _manifest(steam, app_id)
    name = without_disc(str(details.get('name') or installed_name).strip())
    if not name:
        return None
    # Without a known type it counts: the user can ignore it, but lost time does not come back
    kind = str(details.get('type') or 'game').lower()
    return SteamApp(app_id, name, kind in _GAME_TYPES, install_dir, _find_icon(steam, app_id, details))


def save_icon(app, save_path):
    """Save the image that Steam has for the game as a PNG. Returns True if it worked."""
    if not app.icon:
        return False
    try:
        os.makedirs(os.path.dirname(save_path), exist_ok=True)
        with Image.open(app.icon) as image:
            image = image.convert('RGBA')
            image.thumbnail((256, 256))
            image.save(save_path)
        return True
    except (OSError, ValueError):
        logging.warning("Could not read the Steam icon %s", app.icon)
        return False


def app_id_of_exe(exe_path):
    """Return the id of the installed Steam app that an exe belongs to, or None."""
    match = re.match(r'(.*[\\/]steamapps)[\\/]common[\\/]([^\\/]+)[\\/]', os.path.normpath(exe_path), re.IGNORECASE)
    if match:
        for path in glob.glob(os.path.join(glob.escape(match.group(1)), 'appmanifest_*.acf')):
            if _text_value(_read_text(path), 'installdir').lower() == match.group(2).lower():
                return int(re.sub(r'\D', '', os.path.basename(path)) or 0) or None
    return None


def game_key(app_id):
    return f"id:{app_id}"
