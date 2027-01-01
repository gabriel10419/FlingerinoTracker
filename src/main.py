import hashlib
import logging
import os
import sys
import time

# Ensure src's parent directory is in path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

import win32api
import win32event
import winerror
from PyQt5.QtCore import QThread
from PyQt5.QtWidgets import QApplication, QMessageBox
from PyQt5.QtGui import QIcon
from PyQt5.QtNetwork import QLocalServer, QLocalSocket
from src.core.tracker import setup_logging
from src.data.migration import migrate_old_data
from src.data.storage import BASE_PATH, get_app_path, get_resource_path, unify_discs
from src.ui.main_window import MainWindow
from src.utils.startup import update_startup_entry


def _instance_key():
    key = "FlingerinoTracker_SingleInstance_IPC"
    home = os.environ.get('FLINGERINO_HOME')
    if home:  # a separate data folder is a separate instance
        key += "_" + hashlib.sha1(os.path.abspath(home).encode('utf-8')).hexdigest()[:10]
    return key


SINGLE_INSTANCE_KEY = _instance_key()


def _install_excepthook(app):
    """Without this, PyQt5 aborts the process on any unhandled exception."""
    state = {"open": False}

    def hook(exc_type, exc, tb):
        logging.error("Unhandled exception", exc_info=(exc_type, exc, tb))
        # Message boxes are only allowed on the UI thread, one at a time
        if state["open"] or QThread.currentThread() is not app.thread():
            return
        state["open"] = True
        try:
            QMessageBox.critical(
                None, "FlingerinoTracker",
                f"Ocorreu um erro e a ação não foi concluída:\n\n{exc_type.__name__}: {exc}"
            )
        finally:
            state["open"] = False

    sys.excepthook = hook


def _notify_existing_instance():
    """Return True if another instance is already running and was signaled to show."""
    socket = QLocalSocket()
    socket.connectToServer(SINGLE_INSTANCE_KEY)
    if socket.waitForConnected(400):
        socket.write(b"SHOW")
        socket.flush()
        socket.waitForBytesWritten(400)
        socket.disconnectFromServer()
        return True
    return False


def _acquire_instance_mutex():
    """Atomically claim the single instance. Returns the handle, or None if taken."""
    handle = win32event.CreateMutex(None, False, f"Local\\{SINGLE_INSTANCE_KEY}")
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        win32api.CloseHandle(handle)
        return None
    return handle


def _create_instance_server(window):
    # Clean up any stale server socket left after a crash/power outage
    QLocalServer.removeServer(SINGLE_INSTANCE_KEY)
    server = QLocalServer(window)
    if not server.listen(SINGLE_INSTANCE_KEY):
        logging.error("Single-instance server failed: %s", server.errorString())

    def _on_new_connection():
        client = server.nextPendingConnection()
        if client is not None:
            client.waitForReadyRead(200)
            msg = bytes(client.readAll())
            client.disconnectFromServer()
            client.deleteLater()
            if b"SHOW" in msg:
                window.restore_from_tray()

    server.newConnection.connect(_on_new_connection)
    return server


def main():
    app = QApplication(sys.argv)
    _install_excepthook(app)

    # Before the instance check: an older copy may be the one already running
    startup_changed = update_startup_entry()

    # Prevent duplicate instances from double-counting hours
    if _notify_existing_instance():
        sys.exit(0)
    mutex = _acquire_instance_mutex()
    if mutex is None:
        # The other instance is still starting up; ask it to show once it is ready
        for _ in range(10):
            time.sleep(0.3)
            if _notify_existing_instance():
                break
        sys.exit(0)

    # Before the log is opened and before anything reads the user data
    imported = migrate_old_data()
    setup_logging()
    if startup_changed:
        logging.info("Windows startup now launches %s", sys.executable)
    if imported:
        logging.info("Data imported from %s to %s", get_app_path(), BASE_PATH)

    try:
        unify_discs()
    except Exception:
        logging.exception("Could not join the discs of the same game")

    # Keep running in the system tray when the main window is hidden/closed
    app.setQuitOnLastWindowClosed(False)

    icon_path = get_resource_path(os.path.join("assets", "flingers.ico"))
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))

    window = MainWindow()
    app.commitDataRequest.connect(window.on_session_ending)
    app.aboutToQuit.connect(window.shutdown)
    # Keep reference alive for app lifetime
    window._instance_server = _create_instance_server(window)

    if "--minimized" not in sys.argv:
        window.show()

    exit_code = app.exec_()
    win32api.CloseHandle(mutex)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
