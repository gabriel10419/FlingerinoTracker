import sys
import os

# Ensure src's parent directory is in path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from PyQt5.QtWidgets import QApplication
from PyQt5.QtGui import QIcon
from PyQt5.QtNetwork import QLocalServer, QLocalSocket
from src.data.storage import get_resource_path
from src.ui.main_window import MainWindow

SINGLE_INSTANCE_KEY = "FlingerinoTracker_SingleInstance_IPC"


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


def _create_instance_server(window):
    # Clean up any stale server socket left after a crash/power outage
    QLocalServer.removeServer(SINGLE_INSTANCE_KEY)
    server = QLocalServer(window)
    server.listen(SINGLE_INSTANCE_KEY)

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
    # Prevent duplicate instances from double-counting hours
    if _notify_existing_instance():
        sys.exit(0)

    # Keep running in the system tray when the main window is hidden/closed
    app.setQuitOnLastWindowClosed(False)

    icon_path = get_resource_path(os.path.join("assets", "flingers.ico"))
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))

    window = MainWindow()
    # Keep reference alive for app lifetime
    window._instance_server = _create_instance_server(window)

    if "--minimized" not in sys.argv:
        window.show()

    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
