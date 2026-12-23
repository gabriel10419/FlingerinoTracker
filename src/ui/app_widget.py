import os
from PyQt5.QtWidgets import QWidget, QLabel, QVBoxLayout, QHBoxLayout, QPushButton, QSizePolicy
from PyQt5.QtGui import QPixmap, QFont, QFontMetrics
from PyQt5.QtCore import Qt, pyqtSignal


class ElidedLabel(QLabel):
    """Single-line label that truncates with '...' instead of overflowing the card."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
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
        self.name_label = ElidedLabel(self.app_data['name'])
        self.name_label.setFont(QFont("Arial", 13, QFont.Bold))
        self.name_label.setToolTip(self.app_data['name'])
        info_layout.addWidget(self.name_label)

        # Time
        self.time_label = QLabel(self.format_time(self.app_data.get('total_time_seconds', 0)))
        self.time_label.setFont(QFont("Arial", 10))
        self.time_label.setStyleSheet("color: #aaaaaa;")
        info_layout.addWidget(self.time_label)

        # Warning if recovered without linked .exe path
        if not (self.app_data.get('path') or '').strip():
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

        if not (self.app_data.get('path') or '').strip():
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
