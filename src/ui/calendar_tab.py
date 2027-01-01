import calendar
from datetime import date, datetime
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel,
    QPushButton, QScrollArea, QFrame, QMessageBox, QToolTip
)
from PyQt5.QtCore import Qt, QThread, pyqtSignal, QRectF
from PyQt5.QtGui import QPainter, QColor, QPen, QFont
from src.data.storage import (
    LOG_FILE, game_titles, load_apps, load_sessions, merge_active_sessions, split_session_by_day,
    upsert_sessions_bulk
)
from src.core.log_recovery import ScanCancelled, extract_sessions_from_log

MONTH_NAMES_PT = [
    "", "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
    "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro"
]

WEEKDAYS_PT = ["Dom", "Seg", "Ter", "Qua", "Qui", "Sex", "Sáb"]

GAME_PALETTE = [
    "#3b82f6", "#f59e0b", "#10b981", "#ec4899", "#8b5cf6",
    "#06b6d4", "#f97316", "#84cc16", "#ef4444", "#14b8a6",
    "#a855f7", "#eab308",
]


def _format_duration_short(seconds):
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def _color_for_seconds(seconds):
    """Return (bg_hex, fg_hex) based on total hours played in a day."""
    if seconds <= 0:
        return "#f4f4f4", "#222222"  # White = nothing played
    hours = seconds / 3600.0
    if hours < 1.0:
        return "#c6e48b", "#1b3a16"
    if hours < 3.0:
        return "#7bc96f", "#0f2e12"
    if hours < 6.0:
        return "#239a3b", "#ffffff"
    return "#14532d", "#ffffff"


class SessionImportThread(QThread):
    finished_import = pyqtSignal(dict)
    failed_import = pyqtSignal(str)

    def __init__(self, log_path=LOG_FILE):
        super().__init__()
        self.log_path = log_path

    def run(self):
        try:
            res = extract_sessions_from_log(
                self.log_path, should_stop=self.isInterruptionRequested
            )
            if res.get("exists"):
                added = upsert_sessions_bulk(res["sessions"])
                res["added"] = added
            else:
                res["added"] = 0
            self.finished_import.emit(res)
        except ScanCancelled:
            pass
        except Exception as e:
            self.failed_import.emit(str(e))


class DayTimelineWidget(QWidget):
    """Draws a 24-hour horizontal bar (00h -> 24h) showing gameplay blocks."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(58)
        self.setMaximumHeight(68)
        self.setMouseTracking(True)
        self.slices = []
        self.color_map = {}

    def set_data(self, slices, color_map):
        self.slices = slices
        self.color_map = color_map
        self.update()

    def _bar_rect(self):
        margin_x = 10
        return QRectF(margin_x, 8, max(10, self.width() - 2 * margin_x), 26)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        bar = self._bar_rect()

        # Background bar
        painter.setPen(QPen(QColor("#444444"), 1))
        painter.setBrush(QColor("#202020"))
        painter.drawRoundedRect(bar, 4, 4)

        # Hour grid lines & labels
        label_font = QFont("Arial", 7)
        painter.setFont(label_font)
        for hour in range(0, 25, 3):
            x = bar.left() + (hour / 24.0) * bar.width()
            painter.setPen(QPen(QColor("#383838"), 1))
            painter.drawLine(int(x), int(bar.top()), int(x), int(bar.bottom()))

            painter.setPen(QColor("#aaaaaa"))
            text = f"{hour:02d}h"
            tx = int(x - 10)
            if hour == 0:
                tx = int(bar.left())
            elif hour == 24:
                tx = int(bar.right() - 20)
            painter.drawText(tx, int(bar.bottom() + 14), text)

        # Session blocks
        painter.setPen(Qt.NoPen)
        for sl in self.slices:
            start_frac = max(0.0, min(1.0, sl["start_sec"] / 86400.0))
            end_frac = max(start_frac, min(1.0, sl["end_sec"] / 86400.0))
            x1 = bar.left() + start_frac * bar.width()
            w = max(2.0, (end_frac - start_frac) * bar.width())
            color = QColor(self.color_map.get(sl["game"], "#3b82f6"))
            painter.setBrush(color)
            painter.drawRoundedRect(QRectF(x1, bar.top() + 2, w, bar.height() - 4), 2, 2)

    def mouseMoveEvent(self, event):
        if not self.slices:
            return
        bar = self._bar_rect()
        pos = event.pos()
        if not bar.contains(pos):
            QToolTip.hideText()
            return
        frac = (pos.x() - bar.left()) / bar.width()
        sec = frac * 86400.0
        matches = [
            sl for sl in self.slices
            if sl["start_sec"] - 120 <= sec <= sl["end_sec"] + 120
        ]
        if matches:
            lines = [
                f"{sl['name']}: {sl['start_str']} – {sl['end_str']} ({_format_duration_short(sl['duration_seconds'])})"
                for sl in matches
            ]
            QToolTip.showText(event.globalPos(), "\n".join(lines), self)
        else:
            hour = int(sec // 3600)
            minute = int((sec % 3600) // 60)
            QToolTip.showText(event.globalPos(), f"{hour:02d}:{minute:02d} — sem gameplay", self)


class CalendarTab(QWidget):
    def __init__(self, tracker_ref=None, parent=None):
        super().__init__(parent)
        self.tracker_ref = tracker_ref
        today = date.today()
        self.current_year = today.year
        self.current_month = today.month
        self.selected_date_str = today.strftime('%Y-%m-%d')
        self.day_slices = {}   # 'YYYY-MM-DD' -> list of slices
        self.day_totals = {}   # 'YYYY-MM-DD' -> total seconds
        self.color_map = {}    # game -> hex color
        self.import_thread = None
        self.day_buttons = {}  # 'YYYY-MM-DD' -> QPushButton

        self._build_ui()
        self.refresh_data()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(8)

        # Navigation bar
        nav = QHBoxLayout()
        prev_btn = QPushButton("◀")
        prev_btn.setFixedWidth(36)
        prev_btn.setCursor(Qt.PointingHandCursor)
        prev_btn.setStyleSheet(self._nav_btn_style())
        prev_btn.clicked.connect(self.prev_month)
        nav.addWidget(prev_btn)

        self.month_label = QLabel("")
        self.month_label.setAlignment(Qt.AlignCenter)
        self.month_label.setStyleSheet("color: white; font-size: 16px; font-weight: bold;")
        nav.addWidget(self.month_label, 1)

        next_btn = QPushButton("▶")
        next_btn.setFixedWidth(36)
        next_btn.setCursor(Qt.PointingHandCursor)
        next_btn.setStyleSheet(self._nav_btn_style())
        next_btn.clicked.connect(self.next_month)
        nav.addWidget(next_btn)

        self.import_btn = QPushButton("Importar do Log")
        self.import_btn.setCursor(Qt.PointingHandCursor)
        self.import_btn.setStyleSheet("""
            QPushButton {
                background-color: #3a3a3a;
                color: #ffffff;
                border: none;
                padding: 6px 12px;
                border-radius: 5px;
                font-size: 11px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #4f4f4f; }
            QPushButton:disabled { background-color: #2a2a2a; color: #777777; }
        """)
        self.import_btn.clicked.connect(self.import_from_log)
        nav.addWidget(self.import_btn)
        layout.addLayout(nav)

        # Summary + legend row
        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(2, 2, 2, 2)
        self.summary_label = QLabel("")
        self.summary_label.setMinimumHeight(20)
        self.summary_label.setStyleSheet("color: #cccccc; font-size: 11px;")
        meta_row.addWidget(self.summary_label)
        meta_row.addStretch()

        legend_items = [
            ("#f4f4f4", "0h"),
            ("#c6e48b", "<1h"),
            ("#7bc96f", "1-3h"),
            ("#239a3b", "3-6h"),
            ("#14532d", "6h+"),
        ]
        for color_hex, label_txt in legend_items:
            swatch = QLabel()
            swatch.setFixedSize(12, 12)
            swatch.setStyleSheet(
                f"background-color: {color_hex}; border: 1px solid #555; border-radius: 2px;"
            )
            txt = QLabel(label_txt)
            txt.setMinimumHeight(18)
            txt.setStyleSheet("color: #aaaaaa; font-size: 10px;")
            meta_row.addWidget(swatch)
            meta_row.addWidget(txt)
            meta_row.addSpacing(4)
        layout.addLayout(meta_row)

        # Calendar grid container
        cal_frame = QFrame()
        cal_frame.setStyleSheet("QFrame { background-color: #262626; border-radius: 8px; }")
        self.grid_layout = QGridLayout(cal_frame)
        self.grid_layout.setSpacing(4)
        self.grid_layout.setContentsMargins(8, 8, 8, 8)
        layout.addWidget(cal_frame)

        # Day detail panel
        detail_frame = QFrame()
        detail_frame.setStyleSheet("QFrame { background-color: #262626; border-radius: 8px; }")
        detail_layout = QVBoxLayout(detail_frame)
        detail_layout.setContentsMargins(10, 8, 10, 8)
        detail_layout.setSpacing(6)

        self.detail_title = QLabel("Clique em um dia para ver os detalhes")
        self.detail_title.setStyleSheet("color: white; font-size: 13px; font-weight: bold;")
        detail_layout.addWidget(self.detail_title)

        self.timeline = DayTimelineWidget()
        detail_layout.addWidget(self.timeline)

        self.detail_scroll = QScrollArea()
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setStyleSheet("""
            QScrollArea { border: none; background-color: transparent; }
            QWidget { background-color: transparent; }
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
        """)
        self.detail_list_widget = QWidget()
        self.detail_list_layout = QVBoxLayout(self.detail_list_widget)
        self.detail_list_layout.setContentsMargins(0, 0, 0, 0)
        self.detail_list_layout.setSpacing(4)
        self.detail_list_layout.setAlignment(Qt.AlignTop)
        self.detail_scroll.setWidget(self.detail_list_widget)
        detail_layout.addWidget(self.detail_scroll, 1)

        layout.addWidget(detail_frame, 1)

    def _nav_btn_style(self):
        return """
            QPushButton {
                background-color: #333333;
                color: white;
                border: none;
                padding: 5px;
                border-radius: 5px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #4a4a4a; }
        """

    def refresh_data(self):
        sessions = load_sessions()
        if self.tracker_ref is not None:
            active = self.tracker_ref.get_active_sessions_snapshot()
            sessions = merge_active_sessions(sessions, active)

        self.day_slices = {}
        self.day_totals = {}
        titles = game_titles()
        ignored = {a['id'] for a in load_apps() if a.get('ignored')}
        games = {}  # id, or name of a game that is only in the history -> title

        for s in sessions:
            if s.get("app_id") in ignored:
                continue
            game = s["app_id"] if s.get("app_id") in titles else s["name"]
            games[game] = titles.get(game, s["name"])
            for sl in split_session_by_day(s):
                sl["game"], sl["name"] = game, games[game]
                d = sl["date"]
                self.day_slices.setdefault(d, []).append(sl)
                self.day_totals[d] = self.day_totals.get(d, 0) + sl["duration_seconds"]

        self.color_map = {
            game: GAME_PALETTE[idx % len(GAME_PALETTE)]
            for idx, game in enumerate(sorted(games, key=lambda g: (games[g], g)))
        }

        for d in self.day_slices:
            self.day_slices[d].sort(key=lambda x: x["start_sec"])

        self._render_calendar()
        self._render_day_details(self.selected_date_str)

    def _render_calendar(self):
        while self.grid_layout.count():
            item = self.grid_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self.day_buttons = {}

        self.month_label.setText(f"{MONTH_NAMES_PT[self.current_month]} {self.current_year}")

        for col, wd in enumerate(WEEKDAYS_PT):
            lbl = QLabel(wd)
            lbl.setAlignment(Qt.AlignCenter)
            lbl.setStyleSheet("color: #aaaaaa; font-size: 11px; font-weight: bold;")
            self.grid_layout.addWidget(lbl, 0, col)

        cal = calendar.Calendar(firstweekday=6)  # Sunday first
        month_total_secs = 0
        days_played = 0

        for row_idx, week in enumerate(cal.monthdayscalendar(self.current_year, self.current_month), start=1):
            for col_idx, day_num in enumerate(week):
                if day_num == 0:
                    continue
                d_str = f"{self.current_year:04d}-{self.current_month:02d}-{day_num:02d}"
                secs = self.day_totals.get(d_str, 0)
                if secs > 0:
                    month_total_secs += secs
                    days_played += 1

                bg, fg = _color_for_seconds(secs)
                label_text = f"{day_num}"
                if secs >= 3600:
                    label_text += f"\n{secs / 3600:.1f}h"
                elif secs >= 60:
                    label_text += f"\n{int(secs // 60)}m"

                btn = QPushButton(label_text)
                btn.setMinimumHeight(46)
                btn.setCursor(Qt.PointingHandCursor)
                border = "2px solid #00a8ff" if d_str == self.selected_date_str else "1px solid #3a3a3a"
                btn.setStyleSheet(f"""
                    QPushButton {{
                        background-color: {bg};
                        color: {fg};
                        border: {border};
                        border-radius: 6px;
                        font-size: 10px;
                        font-weight: bold;
                    }}
                    QPushButton:hover {{
                        border: 2px solid #00a8ff;
                    }}
                """)
                btn.setToolTip(self._build_day_tooltip(d_str, secs))
                btn.clicked.connect(lambda checked=False, ds=d_str: self.select_day(ds))
                self.grid_layout.addWidget(btn, row_idx, col_idx)
                self.day_buttons[d_str] = btn

        self.summary_label.setText(
            f"Dias jogados: {days_played}  •  Total no mês: {_format_duration_short(month_total_secs)}"
        )

    def _build_day_tooltip(self, d_str, total_secs):
        dt_fmt = f"{d_str[8:10]}/{d_str[5:7]}/{d_str[0:4]}"
        if total_secs <= 0:
            return f"{dt_fmt}\nNada jogado"
        per_game = {}
        for sl in self.day_slices.get(d_str, []):
            name, secs = per_game.get(sl["game"], (sl["name"], 0))
            per_game[sl["game"]] = (name, secs + sl["duration_seconds"])
        lines = [f"{dt_fmt} — Total: {_format_duration_short(total_secs)}"]
        for name, secs in sorted(per_game.values(), key=lambda x: x[1], reverse=True):
            lines.append(f"• {name}: {_format_duration_short(secs)}")
        return "\n".join(lines)

    def select_day(self, d_str):
        self.selected_date_str = d_str
        self._render_calendar()
        self._render_day_details(d_str)

    def jump_to_date(self, d_str):
        """Switch calendar view to the month/year of d_str ('YYYY-MM-DD') and select it."""
        try:
            dt = datetime.strptime(d_str, '%Y-%m-%d')
        except ValueError:
            return
        self.current_year = dt.year
        self.current_month = dt.month
        self.selected_date_str = d_str
        self.refresh_data()

    def _render_day_details(self, d_str):
        while self.detail_list_layout.count():
            item = self.detail_list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

        slices = self.day_slices.get(d_str, [])
        total_secs = self.day_totals.get(d_str, 0)
        dt_fmt = f"{d_str[8:10]}/{d_str[5:7]}/{d_str[0:4]}"

        if not slices:
            self.detail_title.setText(f"{dt_fmt} — Nada jogado")
            self.timeline.set_data([], self.color_map)
            empty = QLabel("Nenhuma sessão registrada neste dia.")
            empty.setStyleSheet("color: #888888; font-size: 11px;")
            self.detail_list_layout.addWidget(empty)
            return

        self.detail_title.setText(f"{dt_fmt} — Total: {_format_duration_short(total_secs)}")
        self.timeline.set_data(slices, self.color_map)

        # Group by game while keeping each session interval
        grouped = {}
        for sl in slices:
            grouped.setdefault(sl["game"], []).append(sl)

        for game, game_slices in sorted(
            grouped.items(),
            key=lambda kv: sum(s["duration_seconds"] for s in kv[1]),
            reverse=True,
        ):
            game_total = sum(s["duration_seconds"] for s in game_slices)
            name = game_slices[0]["name"]
            color_hex = self.color_map.get(game, "#3b82f6")

            row_widget = QWidget()
            row_layout = QVBoxLayout(row_widget)
            row_layout.setContentsMargins(0, 2, 0, 4)
            row_layout.setSpacing(1)

            header = QHBoxLayout()
            swatch = QLabel()
            swatch.setFixedSize(10, 10)
            swatch.setStyleSheet(f"background-color: {color_hex}; border-radius: 2px;")
            header.addWidget(swatch)
            header.addSpacing(4)

            title = QLabel(f"{name} — {_format_duration_short(game_total)}")
            title.setTextFormat(Qt.PlainText)
            title.setStyleSheet("color: #ffffff; font-size: 12px; font-weight: bold;")
            header.addWidget(title)
            header.addStretch()
            row_layout.addLayout(header)

            ranges = [
                f"{s['start_str']}–{s['end_str']} ({_format_duration_short(s['duration_seconds'])})"
                for s in game_slices
            ]
            sessions_lbl = QLabel("Sessões: " + "  |  ".join(ranges))
            sessions_lbl.setWordWrap(True)
            sessions_lbl.setStyleSheet("color: #b0b0b0; font-size: 10px; margin-left: 14px;")
            row_layout.addWidget(sessions_lbl)

            self.detail_list_layout.addWidget(row_widget)

    def prev_month(self):
        if self.current_month == 1:
            self.current_month = 12
            self.current_year -= 1
        else:
            self.current_month -= 1
        self._render_calendar()

    def next_month(self):
        if self.current_month == 12:
            self.current_month = 1
            self.current_year += 1
        else:
            self.current_month += 1
        self._render_calendar()

    def import_from_log(self):
        self.import_btn.setEnabled(False)
        self.import_btn.setText("Importando...")
        self.import_thread = SessionImportThread(LOG_FILE)
        self.import_thread.finished_import.connect(self._on_import_finished)
        self.import_thread.failed_import.connect(self._on_import_failed)
        self.import_thread.start()

    def stop_import(self):
        """Cancel a running import and wait for its thread to end."""
        if self.import_thread is not None:
            self.import_thread.requestInterruption()
            self.import_thread.wait()

    def _on_import_finished(self, res):
        self.import_btn.setEnabled(True)
        self.import_btn.setText("Importar do Log")
        if not res.get("exists"):
            QMessageBox.information(self, "Log não encontrado", "Arquivo tracker_debug.log não encontrado.")
            return
        added = res.get("added", 0)
        elapsed = res.get("elapsed_seconds", 0.0)
        total = len(res.get("sessions", []))
        self.refresh_data()
        QMessageBox.information(
            self,
            "Importação concluída",
            f"{total} sessão(ões) encontrada(s) no log em {elapsed:.2f}s.\n"
            f"{added} nova(s) sessão(ões) adicionada(s) ao calendário."
        )

    def _on_import_failed(self, err):
        self.import_btn.setEnabled(True)
        self.import_btn.setText("Importar do Log")
        QMessageBox.warning(self, "Erro na importação", f"Não foi possível ler o log:\n{err}")
