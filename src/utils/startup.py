import os
import re
import sys

from src.utils.updater import APP_VERSION, _parse_version

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_VALUE_NAME = "FlingerinoTracker"
# Recorded in the startup command so that another copy can tell which one is newer
VERSION_ARG = "--startup-version="

try:
    import winreg
except ImportError:
    winreg = None


def get_startup_command():
    """Return the command line used to launch the app minimized on Windows startup."""
    if getattr(sys, 'frozen', False):
        return f'"{sys.executable}" --minimized {VERSION_ARG}{APP_VERSION}'

    # Running from source: prefer pythonw.exe to avoid a console window
    python_exe = sys.executable
    pythonw_exe = os.path.join(os.path.dirname(python_exe), "pythonw.exe")
    runner = pythonw_exe if os.path.exists(pythonw_exe) else python_exe
    main_script = os.path.abspath(
        os.path.join(os.path.dirname(__file__), os.pardir, "main.py")
    )
    return f'"{runner}" "{main_script}" --minimized {VERSION_ARG}{APP_VERSION}'


def _registered_command():
    if winreg is None:
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, APP_VALUE_NAME)
            return str(value or "")
    except OSError:
        return ""


def _split_version(command):
    """Return (command without the version, version tuple); () if not recorded (<= 1.1.0)."""
    match = re.search(rf"\s*{VERSION_ARG}(\S*)", command)
    if not match:
        return command.strip().lower(), ()
    return (command[:match.start()] + command[match.end():]).strip().lower(), _parse_version(match.group(1))


def is_startup_enabled():
    """True only if Windows is set to launch this copy, not another or a deleted one."""
    return _split_version(_registered_command())[0] == _split_version(get_startup_command())[0]


def update_startup_entry():
    """Make Windows launch this exe if the registered copy is older or no longer exists.

    Only one copy can be registered. Does nothing if startup is off or if the
    registered copy exists and is the same version or newer.
    """
    if not getattr(sys, 'frozen', False) or os.environ.get('FLINGERINO_HOME'):
        return False
    command = _registered_command()
    if not command or command == get_startup_command():
        return False
    target = command.split('"')[1] if command.startswith('"') else command.split(" --")[0]
    if (not is_startup_enabled() and os.path.exists(target)
            and _split_version(command)[1] >= _parse_version(APP_VERSION)):
        return False
    return set_startup_enabled(True)


def set_startup_enabled(enabled):
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            RUN_KEY_PATH,
            0,
            winreg.KEY_SET_VALUE | winreg.KEY_READ,
        ) as key:
            if enabled:
                winreg.SetValueEx(key, APP_VALUE_NAME, 0, winreg.REG_SZ, get_startup_command())
            else:
                try:
                    winreg.DeleteValue(key, APP_VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False
