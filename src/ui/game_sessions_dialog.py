import os
from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QAbstractItemView
)
from PyQt5.QtGui import QPixmap
from PyQt5.QtCore import Qt
from src.data.storage import load_sessions, merge_active_sessions, split_session_by_day


def _format_duration(seconds):
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m {s:02d}s"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{s}s"


class GameSessionsDialog(QDialog):
    def __init__(self, app_data, tracker_ref=None, parent=None):
        super().__init__(parent)
        self.app_data = app_data
        self.tracker_ref = tracker_ref
        self.selected_date = None
        self.row_dates = []

        app_name = app_data.get('name', 'Jogo')
        self.setWindowTitle(f"Sessões — {app_name}")
        self.resize(560, 480)
        self.setStyleSheet("""
            QDialog { background-color: #1e1e1e; color: #ffffff; }
            QLabel { color: #ffffff; }
            QTableWidget {
                background-color: #2b2b2b;
                color: #ffffff;
                gridline-color: #3d3d3d;
                border: none;
                border-radius: 6px;
                outline: none;
            }
            QTableWidget::item:focus {
                outline: none;
                border: none;
            }
            QTableWidget::item:hover {
                background-color: #38495c;
            }
            QTableWidget::item:selected {
                background-color: #007acc;
                color: #ffffff;
            }
            QTableCornerButton::section {
                background-color: #333333;
                border: none;
            }
            QHeaderView {
                background-color: #333333;
                border: none;
            }
            QHeaderView::section {
                background-color: #333333;
                color: #ffffff;
                padding: 6px;
                border: none;
                font-weight: bold;
            }
            QScrollBar:vertical {
                border: none;
                background: #1e1e1e;
                width: 8px;
                margin: 0px;
                border-radius: 4px;
            }
            QScrollBar::handle:vertical {
                background: #555555;
                min-height: 20px;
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
            QPushButton {
                background-color: #3a3a3a;
                color: #ffffff;
                border: none;
                padding: 7px 14px;
                border-radius: 5px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #4f4f4f; }
        """)

        layout = QVBoxLayout(self)

        # Header with icon + name + stats
        header = QHBoxLayout()
        icon_path = app_data.get('icon_path')
        if icon_path and os.path.exists(icon_path):
            pix = QPixmap(icon_path)
            if not pix.isNull():
                icon_lbl = QLabel()
                icon_lbl.setFixedSize(48, 48)
                icon_lbl.setPixmap(pix.scaled(48, 48, Qt.KeepAspectRatio, Qt.SmoothTransformation))
                header.addWidget(icon_lbl)
                header.addSpacing(10)

        info_v = QVBoxLayout()
        title_lbl = QLabel(app_name)
        title_lbl.setStyleSheet("font-size: 16px; font-weight: bold;")
        info_v.addWidget(title_lbl)

        self.summary_lbl = QLabel("")
        self.summary_lbl.setStyleSheet("color: #aaaaaa; font-size: 11px;")
        info_v.addWidget(self.summary_lbl)
        header.addLayout(info_v)
        header.addStretch()
        layout.addLayout(header)

        hint_lbl = QLabel("Clique em qualquer sessão abaixo para pular direto para esse dia no Calendário.")
        hint_lbl.setStyleSheet("color: #99cfff; font-size: 11px;")
        layout.addWidget(hint_lbl)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Data", "Horário", "Duração"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.verticalHeader().setStyleSheet("background-color: #333333; border: none;")
        self.table.setCursor(Qt.PointingHandCursor)
        self.table.cellClicked.connect(self._on_cell_clicked)
        layout.addWidget(self.table, 1)

        footer = QHBoxLayout()
        footer.addStretch()
        close_btn = QPushButton("Fechar")
        close_btn.clicked.connect(self.reject)
        footer.addWidget(close_btn)
        layout.addLayout(footer)

        self._populate()

    def _populate(self):
        target_name = self.app_data.get('name', '').strip().lower()
        target_id = self.app_data.get('id', '')

        all_sessions = load_sessions()
        if self.tracker_ref is not None:
            all_sessions = merge_active_sessions(
                all_sessions, self.tracker_ref.get_active_sessions_snapshot()
            )

        slices = []
        for s in all_sessions:
            match_id = target_id and s.get('app_id') == target_id
            match_name = s.get('name', '').strip().lower() == target_name
            if match_id or match_name:
                slices.extend(split_session_by_day(s))

        # Newest first
        slices.sort(key=lambda x: (x["date"], x["start_sec"]), reverse=True)

        total_secs = sum(sl["duration_seconds"] for sl in slices)
        if not slices:
            self.summary_lbl.setText(
                "Nenhuma sessão registrada ainda (use 'Importar do Log' no Calendário para puxar o histórico)."
            )
            self.summary_lbl.setWordWrap(True)
            return

        self.summary_lbl.setText(
            f"{len(slices)} registro(s)  •  Tempo nas sessões: {_format_duration(total_secs)}"
        )

        self.table.setRowCount(len(slices))
        self.row_dates = []
        for row, sl in enumerate(slices):
            d_str = sl["date"]
            d_fmt = f"{d_str[8:10]}/{d_str[5:7]}/{d_str[0:4]}"
            time_range = f"{sl['start_str']}  –  {sl['end_str']}"
            dur_fmt = _format_duration(sl["duration_seconds"])

            d_item = QTableWidgetItem(d_fmt)
            d_item.setTextAlignment(Qt.AlignCenter)
            t_item = QTableWidgetItem(time_range)
            t_item.setTextAlignment(Qt.AlignCenter)
            dur_item = QTableWidgetItem(dur_fmt)
            dur_item.setTextAlignment(Qt.AlignCenter)

            self.table.setItem(row, 0, d_item)
            self.table.setItem(row, 1, t_item)
            self.table.setItem(row, 2, dur_item)
            self.row_dates.append(d_str)

    def _on_cell_clicked(self, row, col):
        if 0 <= row < len(self.row_dates):
            self.selected_date = self.row_dates[row]
            self.accept()
