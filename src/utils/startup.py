import os
import sys

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_VALUE_NAME = "FlingerinoTracker"

try:
    import winreg
except ImportError:
    winreg = None


def get_startup_command():
    """Return the command line used to launch the app minimized on Windows startup."""
    if getattr(sys, 'frozen', False):
        return f'"{sys.executable}" --minimized'

    # Running from source: prefer pythonw.exe to avoid a console window
    python_exe = sys.executable
    pythonw_exe = os.path.join(os.path.dirname(python_exe), "pythonw.exe")
    runner = pythonw_exe if os.path.exists(pythonw_exe) else python_exe
    main_script = os.path.abspath(
        os.path.join(os.path.dirname(__file__), os.pardir, "main.py")
    )
    return f'"{runner}" "{main_script}" --minimized'


def is_startup_enabled():
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, APP_VALUE_NAME)
            return bool(value)
    except OSError:
        return False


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
