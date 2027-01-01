import os
from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QPixmap
from PyQt5.QtWidgets import (
    QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QScrollArea, QVBoxLayout, QWidget
)
from src.core.emulators import NO_GAME, UNKNOWN, emulator_kind
from src.data.storage import CACHE_DIR, add_emulator, load_emulators, normalize_path, remove_emulator
from src.ui.app_widget import ElidedLabel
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
            detail = "Título lido: " + (titles[0] if titles else "(nenhuma janela)")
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


class EmulatorsTab(QWidget):
    changed = pyqtSignal()

    def __init__(self, tracker, parent=None):
        super().__init__(parent)
        self.tracker = tracker
        self.cards = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 6, 0, 0)

        header = QHBoxLayout()
        header.setContentsMargins(6, 8, 6, 8)
        title = QLabel("Emuladores")
        title.setStyleSheet("font-size: 20px; font-weight: bold; color: white;")
        header.addWidget(title)
        header.addStretch()
        add_btn = QPushButton("+ Adicionar emulador")
        add_btn.setCursor(Qt.PointingHandCursor)
        add_btn.setStyleSheet(_BUTTON % ("#007acc", "#005c99"))
        add_btn.clicked.connect(self.choose_emulator)
        header.addWidget(add_btn)
        layout.addLayout(header)

        hint = QLabel(
            "Adicione o .exe do emulador. Cada jogo aberto nele aparece sozinho na aba Apps, "
            "com as próprias horas. O emulador aberto sem jogo não conta tempo."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #99cfff; font-size: 11px; padding: 0 6px;")
        layout.addWidget(hint)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { border: none; } QWidget { background-color: transparent; }")
        container = QWidget()
        self.list_layout = QVBoxLayout(container)
        self.list_layout.setContentsMargins(6, 4, 10, 4)
        self.list_layout.setAlignment(Qt.AlignTop)
        self.list_layout.setSpacing(10)
        scroll.setWidget(container)
        layout.addWidget(scroll, 1)

        self.refresh()
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.update_status)
        self.timer.start()

    def refresh(self):
        for card in self.cards.values():
            card.setParent(None)
            card.deleteLater()
        self.cards = {}
        for emulator in load_emulators():
            card = EmulatorCard(emulator)
            card.remove_requested.connect(self.remove)
            self.list_layout.addWidget(card)
            self.cards[emulator['id']] = card
        self.update_status()

    def update_status(self):
        if not self.cards:
            return
        status = self.tracker.get_emulator_status()
        for emulator_id, card in self.cards.items():
            card.show_status(status.get(emulator_id))

    def choose_emulator(self):
        path, _ = QFileDialog.getOpenFileName(self, "Selecionar emulador", "", "Executáveis (*.exe)")
        if path:
            self.add(path)

    def add(self, path):
        if any(normalize_path(e['path']) == normalize_path(path) for e in load_emulators()):
            QMessageBox.information(self, "Emulador já adicionado", "Este emulador já está na lista.")
            return
        kind, name = emulator_kind(path)
        os.makedirs(CACHE_DIR, exist_ok=True)
        icon_path = icon_cache_path(path)
        self.tracker.flush_now()
        add_emulator(name, kind, path, icon_path if extract_icon(path, icon_path) else "")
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
