import os
from PyQt5.QtWidgets import QMenu, QWidget, QLabel, QVBoxLayout, QHBoxLayout, QPushButton, QSizePolicy
from PyQt5.QtGui import QPixmap, QFont, QFontMetrics
from PyQt5.QtCore import Qt, pyqtSignal
from src.data.storage import display_name

SCROLL_AREA_STYLE = """
    QScrollArea { border: none; background-color: transparent; }
    QWidget { background-color: transparent; }
    QScrollBar:vertical {
        border: none;
        background: #222222;
        width: 8px;
        margin: 0px;
        border-radius: 4px;
    }
    QScrollBar::handle:vertical {
        background: #555555;
        min-height: 24px;
        border-radius: 4px;
    }
    QScrollBar::handle:vertical:hover {
        background: #777777;
    }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
        height: 0px;
        border: none;
        background: none;
    }
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
        background: none;
    }
    QScrollBar:horizontal {
        height: 0px;
        border: none;
        background: none;
    }
"""


class ElidedLabel(QLabel):
    """Single-line label that truncates with '...' instead of overflowing the card."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setTextFormat(Qt.PlainText)
        self._full_text = text
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(0)

    def setText(self, text):
        self._full_text = text
        self._update_elided()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_elided()

    def _update_elided(self):
        if self.width() <= 0:
            super().setText(self._full_text)
            return
        fm = QFontMetrics(self.font())
        elided = fm.elidedText(self._full_text, Qt.ElideRight, self.width())
        super().setText(elided)


class AppWidget(QWidget):
    remove_requested = pyqtSignal(str, str)  # (app_id, app_name)
    link_exe_requested = pyqtSignal(str, str)  # (app_id, app_name)
    clicked = pyqtSignal(dict)  # app_data
    rename_requested = pyqtSignal(str, str)  # (app_id, app_name)
    join_requested = pyqtSignal(str, str)  # (app_id, app_name)
    label_requested = pyqtSignal(str)  # app_id
    separate_requested = pyqtSignal(str)  # app_id
    activate_requested = pyqtSignal(str)  # app_id
    ignore_requested = pyqtSignal(str)  # app_id
    from_zero_requested = pyqtSignal(str, bool)  # (app_id, count from zero)
    suggestion_answered = pyqtSignal(str, str, bool)  # (app_id, other name, is the same game)

    def __init__(self, app_data, parent=None):
        super().__init__(parent)
        self.app_data = app_data
        self.app_id = app_data['id']
        self.setup_ui()

    def setup_ui(self):
        self.setStyleSheet("""
            QWidget#appCard {
                background-color: #2b2b2b;
                border-radius: 10px;
                border: 1px solid transparent;
                color: #ffffff;
            }
            QWidget#appCard:hover {
                border: 1px solid #007acc;
                background-color: #303030;
            }
            QLabel {
                background-color: transparent;
                color: #ffffff;
            }
        """)
        self.setObjectName("appCard")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Clique para ver as sessões deste jogo")
        self.setFixedHeight(100)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)

        # Icon
        self.icon_label = QLabel()
        self.icon_label.setFixedSize(64, 64)
        icon_path = self.app_data.get('icon_path')
        if icon_path and os.path.exists(icon_path):
            pixmap = QPixmap(icon_path)
            if not pixmap.isNull():
                self.icon_label.setPixmap(
                    pixmap.scaled(64, 64, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                )
        layout.addWidget(self.icon_label)

        layout.addSpacing(12)

        # Info Layout (takes remaining width so buttons never clip off-screen)
        info_layout = QVBoxLayout()
        info_layout.setAlignment(Qt.AlignVCenter)

        # Name (elides cleanly if very long)
        self.name_label = ElidedLabel(display_name(self.app_data))
        self.name_label.setFont(QFont("Arial", 13, QFont.Bold))
        self.name_label.setToolTip(display_name(self.app_data))
        info_layout.addWidget(self.name_label)

        # Time
        self.time_label = QLabel(self.format_time(self.app_data.get('total_time_seconds', 0)))
        self.time_label.setFont(QFont("Arial", 10))
        self.time_label.setStyleSheet("color: #aaaaaa;")
        info_layout.addWidget(self.time_label)

        emulator = self.app_data.get('emulator')
        similar = self.app_data.get('maybe_same_as')
        if similar:
            row = QHBoxLayout()
            row.setSpacing(6)
            question = QLabel(f'É o mesmo jogo que "{similar}"?')
            question.setTextFormat(Qt.PlainText)
            question.setFont(QFont("Arial", 8))
            question.setStyleSheet("color: #e5a93c;")
            row.addWidget(question)
            # Real buttons: a click on a link would also reach the card and open the sessions
            self.same_game_btn = self._answer_button("Sim, juntar", similar, True)
            self.other_game_btn = self._answer_button("Não", similar, False)
            row.addWidget(self.same_game_btn)
            row.addWidget(self.other_game_btn)
            row.addStretch()
            info_layout.addLayout(row)
        elif self.app_data.get('paused'):
            paused_label = QLabel("Pausado: as partidas contam no outro item deste jogo")
            paused_label.setFont(QFont("Arial", 8))
            paused_label.setStyleSheet("color: #e5a93c;")
            info_layout.addWidget(paused_label)
        elif emulator:
            emulator_label = QLabel(emulator)
            emulator_label.setTextFormat(Qt.PlainText)
            emulator_label.setFont(QFont("Arial", 8))
            emulator_label.setStyleSheet("color: #888888;")
            info_layout.addWidget(emulator_label)
        # Warning if recovered without linked .exe path
        elif not (self.app_data.get('path') or '').strip():
            warn_label = QLabel("Sem .exe vinculado")
            warn_label.setFont(QFont("Arial", 8))
            warn_label.setStyleSheet("color: #e5a93c;")
            info_layout.addWidget(warn_label)

        layout.addLayout(info_layout, 1)
        layout.addSpacing(10)

        # Action buttons
        btn_layout = QVBoxLayout()
        btn_layout.setAlignment(Qt.AlignVCenter)
        btn_layout.setSpacing(6)

        if not emulator and not (self.app_data.get('path') or '').strip():
            link_btn = QPushButton("Vincular .exe")
            link_btn.setFixedWidth(96)
            link_btn.setCursor(Qt.PointingHandCursor)
            link_btn.setStyleSheet("""
                QPushButton {
                    background-color: #3a3a3a;
                    color: #f0c060;
                    border: 1px solid #6b5626;
                    padding: 5px 8px;
                    border-radius: 5px;
                    font-size: 11px;
                }
                QPushButton:hover {
                    background-color: #4a4028;
                }
            """)
            link_btn.clicked.connect(
                lambda: self.link_exe_requested.emit(self.app_id, self.app_data['name'])
            )
            btn_layout.addWidget(link_btn)

        options_btn = QPushButton("Opções")
        options_btn.setFixedWidth(96)
        options_btn.setCursor(Qt.PointingHandCursor)
        options_btn.setStyleSheet("""
            QPushButton { background-color: #3a3a3a; color: #dddddd; border: none;
                          padding: 5px 12px; border-radius: 5px; font-size: 11px; }
            QPushButton:hover { background-color: #4f4f4f; color: #ffffff; }
            QPushButton::menu-indicator { image: none; }
        """)
        menu = QMenu(options_btn)
        menu.setStyleSheet("""
            QMenu { background-color: #333333; color: #ffffff; border: 1px solid #555555; }
            QMenu::item { padding: 6px 18px; }
            QMenu::item:selected { background-color: #007acc; }
        """)
        if self.app_data.get('paused'):
            menu.addAction("Contar as partidas aqui").triggered.connect(
                lambda: self.activate_requested.emit(self.app_id))
        menu.addAction("Renomear...").triggered.connect(
            lambda: self.rename_requested.emit(self.app_id, self.app_data['name']))
        menu.addAction("Juntar com outro jogo...").triggered.connect(
            lambda: self.join_requested.emit(self.app_id, self.app_data['name']))
        menu.addAction("Mudar etiqueta...").triggered.connect(
            lambda: self.label_requested.emit(self.app_id))
        if (self.app_data.get('path') or '').strip() or self.app_data.get('game_keys'):
            menu.addAction("Nova contagem com o mesmo nome...").triggered.connect(
                lambda: self.separate_requested.emit(self.app_id))
        menu.addAction("Começar a contar do zero").triggered.connect(
            lambda: self.from_zero_requested.emit(self.app_id, True))
        if self.app_data.get('archived_seconds'):
            old = self.format_time(self.app_data['archived_seconds'])
            menu.addAction(f"Somar de volta as horas antigas ({old})").triggered.connect(
                lambda: self.from_zero_requested.emit(self.app_id, False))
        menu.addAction("Ignorar (esconder)...").triggered.connect(
            lambda: self.ignore_requested.emit(self.app_id))
        options_btn.setMenu(menu)
        btn_layout.addWidget(options_btn)

        remove_btn = QPushButton("Remover")
        remove_btn.setFixedWidth(96)
        remove_btn.setCursor(Qt.PointingHandCursor)
        remove_btn.setStyleSheet("""
            QPushButton {
                background-color: #3a3a3a;
                color: #dddddd;
                border: none;
                padding: 5px 12px;
                border-radius: 5px;
                font-size: 11px;
            }
            QPushButton:hover {
                background-color: #c0392b;
                color: #ffffff;
            }
        """)
        remove_btn.clicked.connect(
            lambda: self.remove_requested.emit(self.app_id, self.app_data['name'])
        )
        btn_layout.addWidget(remove_btn)

        layout.addLayout(btn_layout)

    def _answer_button(self, text, similar, same):
        button = QPushButton(text)
        button.setCursor(Qt.PointingHandCursor)
        button.setStyleSheet("""
            QPushButton { background-color: #3a3a3a; color: #4fb3ff; border: none;
                          padding: 3px 10px; border-radius: 4px; font-size: 11px; }
            QPushButton:hover { background-color: #007acc; color: #ffffff; }
        """)
        button.clicked.connect(lambda: self.suggestion_answered.emit(self.app_id, similar, same))
        return button

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.app_data)
        super().mousePressEvent(event)

    def update_time(self, total_seconds):
        self.time_label.setText(self.format_time(total_seconds))

    def format_time(self, seconds):
        m, s = divmod(int(seconds), 60)
        h, m = divmod(m, 60)
        return f"{h}h {m}m {s}s"
