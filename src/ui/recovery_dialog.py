from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QMessageBox,
    QAbstractItemView
)
from PyQt5.QtCore import Qt, QThread, pyqtSignal
from src.core.log_recovery import ScanCancelled, scan_log_file
from src.data.storage import LOG_FILE, load_apps, upsert_recovered_app


def _format_duration(seconds):
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}h {m}m {s}s"


class LogScanThread(QThread):
    finished_scan = pyqtSignal(dict)
    failed_scan = pyqtSignal(str)

    def __init__(self, log_path=LOG_FILE):
        super().__init__()
        self.log_path = log_path

    def run(self):
        try:
            result = scan_log_file(
                self.log_path, should_stop=self.isInterruptionRequested
            )
            self.finished_scan.emit(result)
        except ScanCancelled:
            pass
        except Exception as e:
            self.failed_scan.emit(str(e))


class RecoveryDialog(QDialog):
    def __init__(self, parent=None, log_path=LOG_FILE):
        super().__init__(parent)
        self.log_path = log_path
        self.scanned_apps = []
        self.recovered_count = 0

        self.setWindowTitle("Recuperar Dados pelo Log")
        self.resize(680, 480)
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
            QPushButton {
                background-color: #3a3a3a;
                color: #ffffff;
                border: none;
                padding: 8px 14px;
                border-radius: 5px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #4d4d4d; }
            QPushButton#primaryBtn { background-color: #007acc; }
            QPushButton#primaryBtn:hover { background-color: #005c99; }
            QPushButton:disabled { background-color: #2a2a2a; color: #666666; }
        """)

        layout = QVBoxLayout(self)

        self.status_label = QLabel("Analisando tracker_debug.log...")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: #cccccc; font-size: 12px;")
        layout.addWidget(self.status_label)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels([
            "Recuperar", "Jogo / App", "Tempo no Log", "Tempo Atual", "Último Registro"
        ])
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.verticalHeader().setStyleSheet("background-color: #333333; border: none;")
        layout.addWidget(self.table)

        note_label = QLabel(
            "Nota: o log guarda apenas o nome do app e os segundos ativos (não o caminho do .exe). "
            "Jogos restaurados ficam prontos para você vincular o .exe na tela principal."
        )
        note_label.setWordWrap(True)
        note_label.setStyleSheet("color: #aaaaaa; font-size: 11px;")
        layout.addWidget(note_label)

        btn_row = QHBoxLayout()
        self.select_missing_btn = QPushButton("Marcar ausentes/maiores")
        self.select_missing_btn.setEnabled(False)
        self.select_missing_btn.clicked.connect(self.select_missing)
        btn_row.addWidget(self.select_missing_btn)

        self.toggle_all_btn = QPushButton("Marcar/Desmarcar todos")
        self.toggle_all_btn.setEnabled(False)
        self.toggle_all_btn.clicked.connect(self.toggle_all)
        btn_row.addWidget(self.toggle_all_btn)

        btn_row.addStretch()

        cancel_btn = QPushButton("Fechar")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        self.recover_btn = QPushButton("Recuperar selecionados")
        self.recover_btn.setObjectName("primaryBtn")
        self.recover_btn.setEnabled(False)
        self.recover_btn.clicked.connect(self.recover_selected)
        btn_row.addWidget(self.recover_btn)

        layout.addLayout(btn_row)

        # Start scanning asynchronously so UI stays responsive
        self.scan_thread = LogScanThread(self.log_path)
        self.scan_thread.finished_scan.connect(self.on_scan_finished)
        self.scan_thread.failed_scan.connect(self.on_scan_failed)
        self.scan_thread.start()

    def stop_scan(self):
        """Cancel the scan and wait for its thread to end."""
        self.scan_thread.requestInterruption()
        self.scan_thread.wait()

    def done(self, result):
        self.stop_scan()
        super().done(result)

    def on_scan_finished(self, result):
        if not result.get("exists"):
            self.status_label.setText(f"Arquivo de log não encontrado:\n{result.get('log_path')}")
            return

        total_lines = result["total_lines"]
        elapsed = result["elapsed_seconds"]
        self.scanned_apps = result["apps"]

        existing_by_name = {
            app.get('name', '').strip().lower(): app for app in load_apps()
        }

        self.table.setRowCount(len(self.scanned_apps))
        for row, entry in enumerate(self.scanned_apps):
            name = entry["name"]
            log_secs = entry["total_time_seconds"]
            existing = existing_by_name.get(name.strip().lower())
            cur_secs = existing.get("total_time_seconds", 0) if existing else None

            should_check = (existing is None) or (log_secs > cur_secs)

            check_item = QTableWidgetItem()
            check_item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            check_item.setCheckState(Qt.Checked if should_check else Qt.Unchecked)
            check_item.setData(Qt.UserRole, row)
            self.table.setItem(row, 0, check_item)

            self.table.setItem(row, 1, QTableWidgetItem(name))
            self.table.setItem(row, 2, QTableWidgetItem(_format_duration(log_secs)))

            if cur_secs is None:
                cur_item = QTableWidgetItem("Ausente / Novo")
                cur_item.setForeground(Qt.yellow)
            elif log_secs > cur_secs:
                cur_item = QTableWidgetItem(_format_duration(cur_secs))
                cur_item.setForeground(Qt.cyan)
            else:
                cur_item = QTableWidgetItem(f"{_format_duration(cur_secs)} (OK)")
                cur_item.setForeground(Qt.lightGray)
            self.table.setItem(row, 3, cur_item)

            self.table.setItem(row, 4, QTableWidgetItem(entry.get("last_seen", "")))

        lines_fmt = f"{total_lines:,}".replace(",", ".")
        self.status_label.setText(
            f"{lines_fmt} linhas analisadas em {elapsed:.2f}s — "
            f"{len(self.scanned_apps)} app(s) encontrado(s) no log."
        )
        has_rows = len(self.scanned_apps) > 0
        self.recover_btn.setEnabled(has_rows)
        self.select_missing_btn.setEnabled(has_rows)
        self.toggle_all_btn.setEnabled(has_rows)

    def on_scan_failed(self, err):
        self.status_label.setText(f"Erro ao ler o log: {err}")

    def select_missing(self):
        existing_by_name = {
            app.get('name', '').strip().lower(): app for app in load_apps()
        }
        for row, entry in enumerate(self.scanned_apps):
            existing = existing_by_name.get(entry["name"].strip().lower())
            cur_secs = existing.get("total_time_seconds", 0) if existing else None
            should_check = (existing is None) or (entry["total_time_seconds"] > cur_secs)
            self.table.item(row, 0).setCheckState(Qt.Checked if should_check else Qt.Unchecked)

    def toggle_all(self):
        all_checked = all(
            self.table.item(r, 0).checkState() == Qt.Checked
            for r in range(self.table.rowCount())
        )
        new_state = Qt.Unchecked if all_checked else Qt.Checked
        for r in range(self.table.rowCount()):
            self.table.item(r, 0).setCheckState(new_state)

    def recover_selected(self):
        recovered = 0
        for row in range(self.table.rowCount()):
            if self.table.item(row, 0).checkState() != Qt.Checked:
                continue
            entry = self.scanned_apps[row]
            upsert_recovered_app(
                name=entry["name"],
                total_time_seconds=entry["total_time_seconds"],
                last_played=entry.get("last_seen") or None,
                path=entry.get("suggested_path", ""),
                icon_path=entry.get("suggested_icon", ""),
            )
            recovered += 1

        if recovered == 0:
            QMessageBox.information(self, "Nada selecionado", "Marque pelo menos um item para recuperar.")
            return

        self.recovered_count = recovered
        QMessageBox.information(
            self,
            "Recuperação concluída",
            f"{recovered} app(s) recuperado(s) do log com sucesso."
        )
        self.accept()
