import os
from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QPixmap
from PyQt5.QtWidgets import (
    QCheckBox, QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QScrollArea, QVBoxLayout, QWidget
)
from src.core.emulators import NO_GAME, UNKNOWN, emulator_kind
from src.core.discord_rpc import load_settings, save_settings
from src.core.steam import steam_path
from src.data import storage
from src.data.storage import (
    CACHE_DIR, display_name, load_apps, load_emulators, normalize_path, remove_emulator, set_ignored
)
from src.ui.app_widget import SCROLL_AREA_STYLE, ElidedLabel
from src.utils.icons import extract_icon, icon_cache_path

_BUTTON = """
    QPushButton { background-color: %s; color: white; border: none; padding: 8px 15px;
                  border-radius: 5px; font-weight: bold; }
    QPushButton:hover { background-color: %s; }
"""


class EmulatorCard(QWidget):
    remove_requested = pyqtSignal(str, str)  # (emulator_id, name)

    def __init__(self, emulator, parent=None):
        super().__init__(parent)
        self.setObjectName("emulatorCard")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet("""
            QWidget#emulatorCard { background-color: #2b2b2b; border-radius: 10px; }
            QLabel { background-color: transparent; color: #ffffff; }
        """)
        self.setFixedHeight(100)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)

        icon = QLabel()
        icon.setFixedSize(64, 64)
        pixmap = QPixmap(emulator.get('icon_path') or "")
        if not pixmap.isNull():
            icon.setPixmap(pixmap.scaled(64, 64, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        layout.addWidget(icon)
        layout.addSpacing(12)

        info = QVBoxLayout()
        info.setAlignment(Qt.AlignVCenter)
        name = ElidedLabel(emulator['name'])
        name.setStyleSheet("font-size: 17px; font-weight: bold;")
        info.addWidget(name)
        self.status = ElidedLabel("")
        info.addWidget(self.status)
        self.detail = ElidedLabel(emulator['path'])
        self.detail.setStyleSheet("color: #888888; font-size: 11px;")
        self.detail.setToolTip(emulator['path'])
        info.addWidget(self.detail)
        layout.addLayout(info, 1)

        remove_btn = QPushButton("Remover")
        remove_btn.setFixedWidth(96)
        remove_btn.setCursor(Qt.PointingHandCursor)
        remove_btn.setStyleSheet("""
            QPushButton { background-color: #3a3a3a; color: #dddddd; border: none;
                          padding: 5px 12px; border-radius: 5px; font-size: 11px; }
            QPushButton:hover { background-color: #c0392b; color: #ffffff; }
        """)
        remove_btn.clicked.connect(lambda: self.remove_requested.emit(emulator['id'], emulator['name']))
        layout.addWidget(remove_btn)
        self._path = emulator['path']
        self.show_status(None)

    def show_status(self, status):
        if status is None:
            text, color, detail = "Fechado", "#888888", self._path
        else:
            titles, game = status
            detail = "Título lido: " + (" ".join(titles[0].split()) if titles else "(nenhuma janela)")
            if game == NO_GAME:
                text, color = "Aberto, sem jogo", "#aaaaaa"
            elif game == UNKNOWN:
                text, color = "Jogando: jogo não identificado", "#e5a93c"
            else:
                text, color = f"Jogando: {game}", "#4ec97b"
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {color}; font-size: 13px;")
        self.detail.setText(detail)
        self.detail.setToolTip(detail)


class SteamCard(QWidget):
    toggled = pyqtSignal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("steamCard")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet("""
            QWidget#steamCard { background-color: #2b2b2b; border-radius: 10px; }
            QLabel { background-color: transparent; color: #ffffff; }
            QCheckBox { background-color: transparent; color: #ffffff; font-size: 14px; font-weight: bold; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        self.checkbox = QCheckBox("Detectar jogos da Steam")
        self.checkbox.setChecked(bool(load_settings().get("steam_enabled")))
        self.checkbox.toggled.connect(self.toggled)
        layout.addWidget(self.checkbox)
        self.status = ElidedLabel("")
        layout.addWidget(self.status)
        self.installed = bool(steam_path())
        self.checkbox.setEnabled(self.installed or self.checkbox.isChecked())

    def show_status(self, games):
        if not self.installed:
            text, color = "Steam não encontrada neste computador", "#888888"
        elif not self.checkbox.isChecked():
            text, color = "Desligado. Programas da Steam, como o Blender, vão direto para os ignorados.", "#888888"
        elif games is None:
            text, color = "Steam fechada", "#888888"
        elif not games:
            text, color = "Steam aberta, sem jogo", "#aaaaaa"
        else:
            text, color = "Jogando: " + ", ".join(games), "#4ec97b"
        self.status.setText(text)
        self.status.setToolTip(text)
        self.status.setStyleSheet(f"color: {color}; font-size: 12px;")


class IgnoredRow(QWidget):
    restore_requested = pyqtSignal(str)  # app_id

    def __init__(self, app, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 2, 14, 2)
        minutes = int(app['total_time_seconds']) // 60
        source = f"  ·  {app['emulator']}" if app.get('emulator') else ""
        name = ElidedLabel(f"{display_name(app)}  ·  {minutes // 60}h {minutes % 60}m{source}")
        name.setToolTip(display_name(app))
        name.setStyleSheet("color: #cccccc; font-size: 12px;")
        layout.addWidget(name, 1)
        self.restore_btn = QPushButton("Mostrar na lista")
        self.restore_btn.setCursor(Qt.PointingHandCursor)
        self.restore_btn.setStyleSheet("""
            QPushButton { background-color: #3a3a3a; color: #dddddd; border: none;
                          padding: 5px 12px; border-radius: 5px; font-size: 11px; }
            QPushButton:hover { background-color: #007acc; color: #ffffff; }
        """)
        self.restore_btn.clicked.connect(lambda: self.restore_requested.emit(app['id']))
        layout.addWidget(self.restore_btn)


def _hint(text):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color: #99cfff; font-size: 11px;")
    return label


def _title(text):
    label = QLabel(text)
    label.setStyleSheet("font-size: 17px; font-weight: bold; color: white;")
    return label


class DetectionTab(QWidget):
    """Steam and emulators, whose games are found without adding them, and the ignored games."""
    changed = pyqtSignal()

    def __init__(self, tracker, parent=None):
        super().__init__(parent)
        self.tracker = tracker
        self.cards = {}
        self.ignored_rows = []
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 6, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet(SCROLL_AREA_STYLE)
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(6, 8, 10, 4)
        layout.setAlignment(Qt.AlignTop)
        layout.setSpacing(10)
        scroll.setWidget(container)
        outer.addWidget(scroll)

        self.steam_card = SteamCard()
        self.steam_card.toggled.connect(self.set_steam_enabled)
        layout.addWidget(self.steam_card)

        layout.addWidget(_title("Ignorados"))
        self.ignored_hint = _hint("")
        layout.addWidget(self.ignored_hint)
        self.ignored_layout = QVBoxLayout()
        self.ignored_layout.setSpacing(2)
        layout.addLayout(self.ignored_layout)

        header = QHBoxLayout()
        header.addWidget(_title("Emuladores"))
        header.addStretch()
        add_btn = QPushButton("+ Adicionar emulador")
        add_btn.setCursor(Qt.PointingHandCursor)
        add_btn.setStyleSheet(_BUTTON % ("#007acc", "#005c99"))
        add_btn.clicked.connect(self.choose_emulator)
        header.addWidget(add_btn)
        layout.addLayout(header)
        layout.addWidget(_hint(
            "Adicione o .exe do emulador. Cada jogo aberto nele aparece sozinho na aba Apps, "
            "com as próprias horas. O emulador aberto sem jogo não conta tempo."))
        self.list_layout = QVBoxLayout()
        self.list_layout.setSpacing(10)
        layout.addLayout(self.list_layout)

        self.refresh()
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.update_status)
        self.timer.start()

    def refresh(self):
        for widget in list(self.cards.values()) + self.ignored_rows:
            widget.setParent(None)
            widget.deleteLater()
        self.cards = {}
        for emulator in load_emulators():
            card = EmulatorCard(emulator)
            card.remove_requested.connect(self.remove)
            self.list_layout.addWidget(card)
            self.cards[emulator['id']] = card
        self.ignored_rows = []
        for app in load_apps():
            if app.get('ignored'):
                row = IgnoredRow(app)
                row.restore_requested.connect(self.restore)
                self.ignored_layout.addWidget(row)
                self.ignored_rows.append(row)
        self.ignored_hint.setText(
            "As horas e as sessões destes itens continuam sendo contadas, mas eles não aparecem na "
            "lista nem no Calendário." if self.ignored_rows else
            "Nada ignorado. Para esconder um jogo, use Opções > Ignorar na aba Apps.")
        self.update_status()

    def update_status(self):
        self.steam_card.show_status(self.tracker.get_steam_status())
        if self.cards:
            status = self.tracker.get_emulator_status()
            for emulator_id, card in self.cards.items():
                card.show_status(status.get(emulator_id))

    def set_steam_enabled(self, enabled):
        save_settings({**load_settings(), "steam_enabled": enabled})
        self.tracker.reload_apps()
        self.update_status()

    def restore(self, app_id):
        self.tracker.flush_now()
        set_ignored(app_id, False)
        self.changed.emit()

    def choose_emulator(self):
        path, _ = QFileDialog.getOpenFileName(self, "Selecionar emulador", "", "Executáveis (*.exe)")
        if path:
            self.add_emulator(path)

    def add_emulator(self, path):
        if any(normalize_path(e['path']) == normalize_path(path) for e in load_emulators()):
            QMessageBox.information(self, "Emulador já adicionado", "Este emulador já está na lista.")
            return
        kind, name = emulator_kind(path)
        os.makedirs(CACHE_DIR, exist_ok=True)
        icon_path = icon_cache_path(path)
        self.tracker.flush_now()
        storage.add_emulator(name, kind, path, icon_path if extract_icon(path, icon_path) else "")
        self.tracker.reload_apps()
        self.refresh()
        self.changed.emit()

    def remove(self, emulator_id, name):
        reply = QMessageBox.question(
            self, "Remover emulador",
            f"Parar de detectar os jogos de \"{name}\"?\n\nOs jogos e as horas deles continuam na aba Apps.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply == QMessageBox.Yes:
            self.tracker.flush_now()
            remove_emulator(emulator_id)
            self.tracker.reload_apps()
            self.refresh()
            self.changed.emit()
