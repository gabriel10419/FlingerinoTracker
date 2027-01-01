import logging
import os
from PyQt5.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QScrollArea,
    QPushButton, QFileDialog, QInputDialog, QLabel,
    QHBoxLayout, QMessageBox, QSystemTrayIcon, QMenu,
    QAction, QCheckBox, QApplication, QStyle, QTabWidget
)
from PyQt5.QtGui import QIcon
from PyQt5.QtCore import Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from src.ui.app_widget import SCROLL_AREA_STYLE, AppWidget
from src.ui.recovery_dialog import RecoveryDialog
from src.ui.calendar_tab import CalendarTab
from src.ui.detection_tab import DetectionTab
from src.ui.game_sessions_dialog import GameSessionsDialog
from src.core import steam
from src.core.emulators import is_known_emulator
from src.core.tracker import TrackerThread
from src.core.discord_rpc import DEFAULT_DISCORD_CLIENT_ID, load_settings, save_settings
from src.data.storage import (
    BASE_PATH, CACHE_DIR, get_resource_path, load_apps,
    add_app, find_app_by_path, pop_storage_notices, remove_app, update_app_path,
    dismiss_suggestion, display_name, load_emulators, normalize_path, other_games, set_active,
    set_count_from_zero, set_ignored, set_label, start_separate
)
from src.utils.icons import extract_icon, icon_cache_path
from src.utils.startup import is_startup_enabled, set_startup_enabled
from src.utils.updater import APP_VERSION, check_for_updates

UPDATE_CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000  # 6 hours


class UpdateCheckThread(QThread):
    update_found = pyqtSignal(dict)

    def run(self):
        info = check_for_updates()
        if info:
            self.update_found.emit(info)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("FlingerinoTracker")
        self.resize(660, 760)
        self.setMinimumWidth(560)
        self.setStyleSheet("""
            QMainWindow { background-color: #1e1e1e; }
            QTabWidget::pane { border: none; background-color: #1e1e1e; }
            QTabBar::tab {
                background-color: #2b2b2b;
                color: #cccccc;
                padding: 8px 22px;
                min-width: 110px;
                margin-right: 4px;
                border-top-left-radius: 6px;
                border-top-right-radius: 6px;
                font-size: 13px;
            }
            QTabBar::tab:selected {
                background-color: #007acc;
                color: #ffffff;
                font-weight: bold;
            }
            QTabBar::tab:hover:!selected {
                background-color: #3a3a3a;
            }
        """)

        self._quitting = False
        self._session_ending = False
        self._tray_notified = False
        self.app_icon = self._load_app_icon()
        self.setWindowIcon(self.app_icon)

        self.central_widget = QWidget()
        self.setCentralWidget(self.central_widget)
        self.main_layout = QVBoxLayout(self.central_widget)

        # Optional non-intrusive update banner (hidden unless a newer release is found)
        self._update_url = ""
        self._update_thread = None
        self.update_banner = QWidget()
        self.update_banner.setStyleSheet("""
            QWidget {
                background-color: #1f4e78;
                border-radius: 6px;
            }
            QLabel { color: #ffffff; font-size: 11px; font-weight: bold; }
            QPushButton {
                background-color: #007acc;
                color: #ffffff;
                border: none;
                padding: 4px 10px;
                border-radius: 4px;
                font-size: 11px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #0090f0; }
            QPushButton#dismissBtn {
                background-color: transparent;
                color: #cfe4f7;
                font-weight: normal;
            }
            QPushButton#dismissBtn:hover { color: #ffffff; }
        """)
        ub_layout = QHBoxLayout(self.update_banner)
        ub_layout.setContentsMargins(10, 6, 8, 6)
        self.update_label = QLabel("")
        ub_layout.addWidget(self.update_label)
        ub_layout.addStretch()
        dl_btn = QPushButton("Baixar")
        dl_btn.setCursor(Qt.PointingHandCursor)
        dl_btn.clicked.connect(self._open_update_url)
        ub_layout.addWidget(dl_btn)
        dismiss_btn = QPushButton("Depois")
        dismiss_btn.setObjectName("dismissBtn")
        dismiss_btn.setCursor(Qt.PointingHandCursor)
        dismiss_btn.clicked.connect(self.update_banner.hide)
        ub_layout.addWidget(dismiss_btn)
        self.update_banner.hide()
        self.main_layout.addWidget(self.update_banner)

        # Start Tracker first so CalendarTab can read live active sessions
        self.tracker = TrackerThread()

        self.tabs = QTabWidget()
        self.tabs.tabBar().setElideMode(Qt.ElideNone)
        self.tabs.tabBar().setExpanding(False)
        self.main_layout.addWidget(self.tabs, 1)

        # Tab 1: Apps
        self.apps_tab = QWidget()
        self.apps_tab_layout = QVBoxLayout(self.apps_tab)
        self.apps_tab_layout.setContentsMargins(0, 6, 0, 0)
        self.setup_header()
        self.setup_list()
        self.tabs.addTab(self.apps_tab, "Apps")

        # Tab 2: Steam, emulators and ignored games
        self.detection_tab = DetectionTab(self.tracker)
        self.detection_tab.changed.connect(self._refresh_games)
        self.tabs.addTab(self.detection_tab, "Detecção")

        # Tab 3: Calendar
        self.calendar_tab = CalendarTab(tracker_ref=self.tracker)
        self.tabs.addTab(self.calendar_tab, "Calendário")
        self.tabs.currentChanged.connect(self.on_tab_changed)

        self.setup_footer()
        self.setup_tray()

        self.widgets = {}  # Map app_id -> AppWidget

        # Load initial apps
        self.refresh_list()

        # Connect and start tracker
        self.tracker.time_updated.connect(self.on_time_update)
        self.tracker.session_updated.connect(self.on_session_updated)
        self.tracker.game_detected.connect(self.on_game_detected)
        self.tracker.start()

        # Tell the user when a data file had to be restored from a backup
        self.notice_timer = QTimer(self)
        self.notice_timer.setInterval(5000)
        self.notice_timer.timeout.connect(self._show_storage_notices)
        self.notice_timer.start()

        # Best-effort periodic update check (silent if offline or unconfigured)
        self.update_timer = QTimer(self)
        self.update_timer.setInterval(UPDATE_CHECK_INTERVAL_MS)
        self.update_timer.timeout.connect(self.start_update_check)
        self.update_timer.start()
        QTimer.singleShot(10000, self.start_update_check)

    def _load_app_icon(self):
        icon_path = get_resource_path(os.path.join("assets", "flingers.ico"))
        if os.path.exists(icon_path):
            return QIcon(icon_path)
        return self.style().standardIcon(QStyle.SP_ComputerIcon)

    def setup_header(self):
        header = QWidget()
        header.setFixedHeight(56)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(6, 0, 6, 0)

        title = QLabel("Tracked Apps")
        title.setStyleSheet("color: white; font-size: 20px; font-weight: bold;")
        header_layout.addWidget(title)

        header_layout.addStretch()

        recover_btn = QPushButton("Recuperar do Log")
        recover_btn.setCursor(Qt.PointingHandCursor)
        recover_btn.setStyleSheet("""
            QPushButton {
                background-color: #3a3a3a;
                color: white;
                border: none;
                padding: 8px 12px;
                border-radius: 5px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #4f4f4f;
            }
        """)
        recover_btn.clicked.connect(self.open_recovery_dialog)
        header_layout.addWidget(recover_btn)

        add_btn = QPushButton("+ Add App")
        add_btn.setCursor(Qt.PointingHandCursor)
        add_btn.setStyleSheet("""
            QPushButton {
                background-color: #007acc;
                color: white;
                border: none;
                padding: 8px 15px;
                border-radius: 5px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #005c99;
            }
        """)
        add_btn.clicked.connect(self.add_app_handler)
        header_layout.addWidget(add_btn)

        self.apps_tab_layout.addWidget(header)

    def setup_list(self):
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet(SCROLL_AREA_STYLE)

        self.list_container = QWidget()
        self.list_layout = QVBoxLayout(self.list_container)
        self.list_layout.setContentsMargins(6, 4, 10, 4)
        self.list_layout.setAlignment(Qt.AlignTop)
        self.list_layout.setSpacing(10)

        self.scroll.setWidget(self.list_container)
        self.apps_tab_layout.addWidget(self.scroll)

    def setup_footer(self):
        settings = load_settings()
        footer = QWidget()
        footer_vbox = QVBoxLayout(footer)
        footer_vbox.setContentsMargins(6, 4, 6, 4)
        footer_vbox.setSpacing(4)

        row1 = QHBoxLayout()
        self.startup_checkbox = QCheckBox("Iniciar com o Windows (em segundo plano)")
        self.startup_checkbox.setStyleSheet("color: #cccccc; font-size: 12px;")
        self.startup_checkbox.setChecked(is_startup_enabled())
        self.startup_checkbox.toggled.connect(self.on_startup_toggled)
        row1.addWidget(self.startup_checkbox)
        row1.addStretch()

        hide_btn = QPushButton("Minimizar para Bandeja")
        hide_btn.setCursor(Qt.PointingHandCursor)
        hide_btn.setStyleSheet("""
            QPushButton {
                background-color: #2f2f2f;
                color: #cccccc;
                border: 1px solid #444444;
                padding: 5px 10px;
                border-radius: 4px;
                font-size: 11px;
            }
            QPushButton:hover { background-color: #3f3f3f; color: white; }
        """)
        hide_btn.clicked.connect(self.hide_to_tray)
        row1.addWidget(hide_btn)
        footer_vbox.addLayout(row1)

        row2 = QHBoxLayout()
        self.discord_checkbox = QCheckBox("Discord Rich Presence")
        self.discord_checkbox.setStyleSheet("color: #cccccc; font-size: 12px;")
        self.discord_checkbox.setChecked(settings.get("discord_rpc_enabled", True))
        self.discord_checkbox.toggled.connect(self.on_discord_toggled)
        row2.addWidget(self.discord_checkbox)
        row2.addStretch()

        version_label = QLabel(f"Versão {APP_VERSION}")
        version_label.setStyleSheet("color: #888888; font-size: 11px;")
        row2.addWidget(version_label)

        data_btn = QPushButton("Abrir pasta de dados")
        data_btn.setCursor(Qt.PointingHandCursor)
        data_btn.setToolTip(BASE_PATH)
        data_btn.setStyleSheet(hide_btn.styleSheet())
        data_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(BASE_PATH)))
        row2.addWidget(data_btn)
        footer_vbox.addLayout(row2)

        self.main_layout.addWidget(footer)

    def setup_tray(self):
        self.tray_icon = QSystemTrayIcon(self.app_icon, self)
        self.tray_icon.setToolTip(f"FlingerinoTracker v{APP_VERSION}")

        tray_menu = QMenu()

        open_action = QAction("Abrir", self)
        open_action.triggered.connect(self.restore_from_tray)
        tray_menu.addAction(open_action)

        self.tray_startup_action = QAction("Iniciar com o Windows", self)
        self.tray_startup_action.setCheckable(True)
        self.tray_startup_action.setChecked(is_startup_enabled())
        self.tray_startup_action.triggered.connect(self.on_startup_toggled)
        tray_menu.addAction(self.tray_startup_action)

        self.tray_discord_action = QAction("Discord Rich Presence", self)
        self.tray_discord_action.setCheckable(True)
        self.tray_discord_action.setChecked(load_settings().get("discord_rpc_enabled", True))
        self.tray_discord_action.triggered.connect(self.on_discord_toggled)
        tray_menu.addAction(self.tray_discord_action)

        tray_menu.addSeparator()

        quit_action = QAction("Sair", self)
        quit_action.triggered.connect(self.quit_app)
        tray_menu.addAction(quit_action)

        self.tray_icon.setContextMenu(tray_menu)
        self.tray_icon.activated.connect(self.on_tray_activated)
        self.tray_icon.show()

    def on_tab_changed(self, index):
        if self.tabs.widget(index) is self.calendar_tab:
            self.calendar_tab.refresh_data()
        elif self.tabs.widget(index) is self.detection_tab:
            self.detection_tab.refresh()

    def on_session_updated(self):
        if self.tabs.currentWidget() is self.calendar_tab:
            self.calendar_tab.refresh_data()

    def on_tray_activated(self, reason):
        # A double click also emits Trigger first; handling both would toggle twice
        if reason == QSystemTrayIcon.Trigger:
            if self.isVisible() and not self.isMinimized():
                self.hide()
            else:
                self.restore_from_tray()

    def restore_from_tray(self):
        self.setWindowState((self.windowState() & ~Qt.WindowMinimized) | Qt.WindowActive)
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def hide_to_tray(self):
        self.hide()
        if not self._tray_notified and self.tray_icon.isVisible():
            self._tray_notified = True
            self.tray_icon.showMessage(
                "FlingerinoTracker",
                "O programa continua rodando em segundo plano perto do relógio.",
                QSystemTrayIcon.Information,
                3000,
            )

    def on_startup_toggled(self, checked):
        ok = set_startup_enabled(checked)
        if not ok:
            QMessageBox.warning(
                self,
                "Erro",
                "Não foi possível alterar a inicialização automática com o Windows."
            )
            checked = is_startup_enabled()

        self.startup_checkbox.blockSignals(True)
        self.startup_checkbox.setChecked(checked)
        self.startup_checkbox.blockSignals(False)

        self.tray_startup_action.blockSignals(True)
        self.tray_startup_action.setChecked(checked)
        self.tray_startup_action.blockSignals(False)

    def on_discord_toggled(self, checked):
        settings = load_settings()
        settings["discord_rpc_enabled"] = bool(checked)
        settings["discord_client_id"] = DEFAULT_DISCORD_CLIENT_ID
        save_settings(settings)
        self.tracker.configure_discord(
            DEFAULT_DISCORD_CLIENT_ID,
            bool(checked),
            settings.get("discord_default_image", ""),
        )

        self.discord_checkbox.blockSignals(True)
        self.discord_checkbox.setChecked(checked)
        self.discord_checkbox.blockSignals(False)

        self.tray_discord_action.blockSignals(True)
        self.tray_discord_action.setChecked(checked)
        self.tray_discord_action.blockSignals(False)

    def refresh_list(self):
        for i in reversed(range(self.list_layout.count())):
            item = self.list_layout.itemAt(i)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self.widgets = {}

        for app in load_apps():
            if app.get('ignored'):
                continue
            widget = AppWidget(app)
            widget.remove_requested.connect(self.remove_app_handler)
            widget.link_exe_requested.connect(self.link_exe_handler)
            widget.clicked.connect(self.open_game_sessions)
            widget.rename_requested.connect(self.rename_handler)
            widget.join_requested.connect(self.join_handler)
            widget.label_requested.connect(self.label_handler)
            widget.separate_requested.connect(self.separate_handler)
            widget.activate_requested.connect(self.activate_handler)
            widget.ignore_requested.connect(self.ignore_handler)
            widget.from_zero_requested.connect(self.count_from_zero_handler)
            widget.suggestion_answered.connect(self.suggestion_handler)
            self.list_layout.addWidget(widget)
            self.widgets[app['id']] = widget

    def add_app_handler(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self, "Select Executable", "", "Executables (*.exe)"
        )
        if file_path:
            existing = find_app_by_path(file_path)
            if existing is not None:
                QMessageBox.information(
                    self, "App já adicionado",
                    f"Este executável já está na lista como \"{existing['name']}\"."
                    + (" Ele está em Detecção > Ignorados." if existing.get('ignored') else "")
                )
                return
            if self._offer_emulators_tab(file_path) or self._is_listed_steam_game(file_path):
                return
            default_name = os.path.splitext(os.path.basename(file_path))[0].title()
            name, ok = QInputDialog.getText(
                self, "App Name", "Enter a name for this app:", text=default_name
            )
            name = name.strip()
            if ok and name:
                self.tracker.flush_now()
                os.makedirs(CACHE_DIR, exist_ok=True)
                icon_save_path = icon_cache_path(file_path)
                extracted = extract_icon(file_path, icon_save_path)
                add_app(name, file_path, icon_save_path if extracted else "")
                self.tracker.reload_apps()
                self.refresh_list()

    def _offer_emulators_tab(self, file_path):
        """Return True if this exe belongs in the emulators tab and must not be added here."""
        if any(normalize_path(e['path']) == normalize_path(file_path) for e in load_emulators()):
            QMessageBox.information(
                self, "É um emulador",
                "Este executável já está na aba Detecção. Os jogos dele aparecem aqui sozinhos.")
            return True
        if not is_known_emulator(file_path):
            return False
        reply = QMessageBox.question(
            self, "É um emulador",
            "Este executável é um emulador. Adicionar na aba Detecção, para contar "
            "cada jogo separadamente?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if reply != QMessageBox.Yes:
            return False
        self.tabs.setCurrentWidget(self.detection_tab)
        self.detection_tab.add_emulator(file_path)
        return True

    def _is_listed_steam_game(self, file_path):
        """Tell the user when Steam detection already counts the game of this exe."""
        steam_id = steam.app_id_of_exe(file_path)
        key = f"steam:{steam.game_key(steam_id)}"
        app = next((a for a in load_apps() if key in a.get('game_keys', [])), None) if steam_id else None
        if app is None or not load_settings().get("steam_enabled"):
            return False
        QMessageBox.information(
            self, "App já adicionado",
            f"Este jogo já está na lista como \"{display_name(app)}\", detectado pela Steam."
            + (" Ele está em Detecção > Ignorados." if app.get('ignored') else ""))
        return True

    def ignore_handler(self, app_id):
        app = next((a for a in load_apps() if a['id'] == app_id), None)
        if app is None:
            return
        reply = QMessageBox.question(
            self, "Ignorar jogo",
            f"Esconder \"{display_name(app)}\" da lista e do Calendário?\n\nAs horas e as sessões continuam "
            "sendo contadas. Para mostrar de novo, use Detecção > Ignorados.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if reply == QMessageBox.Yes:
            self.tracker.flush_now()
            set_ignored(app_id, True)
            self._refresh_games()

    def on_game_detected(self, name, created):
        self.refresh_list()
        self.detection_tab.refresh()
        if created:
            self.tray_icon.showMessage(
                "Novo jogo detectado", f"{name} foi adicionado à lista.",
                QSystemTrayIcon.Information, 5000)

    def rename_handler(self, app_id, app_name):
        text = app_name
        while True:
            text, ok = QInputDialog.getText(
                self, "Renomear", f"Novo nome para \"{app_name}\":", text=text)
            new_name = text.strip()
            if not ok or not new_name or new_name == app_name:
                return
            existing = None
            if new_name.lower() != app_name.strip().lower():
                existing = next((g for g in other_games(app_id)
                                 if g["name"].strip().lower() == new_name.lower()), None)
            if existing is not None:
                reply = QMessageBox.question(
                    self, "Nome já usado",
                    f"Já existe um jogo chamado \"{existing['name']}\", na lista ou no histórico.\n\n"
                    "Usar o mesmo nome assim mesmo? Os dois continuam separados, cada um com as "
                    "próprias horas. Se for o mesmo jogo, use Opções > Juntar com outro jogo.",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if reply != QMessageBox.Yes:
                    continue
            self.tracker.rename_game(app_id, new_name)
            self._refresh_games()
            if existing is not None:
                self.label_handler(app_id)
            return

    def join_handler(self, app_id, app_name):
        games = other_games(app_id)
        if not games:
            QMessageBox.information(self, "Juntar jogos", "Não há outro jogo para juntar.")
            return
        choices = {}
        for game in games:
            minutes = int(game["seconds"]) // 60
            text = f"{game['title']}  ({minutes // 60}h {minutes % 60}m)"
            unique, number = text, 2
            while unique in choices:
                unique, number = f"{text} #{number}", number + 1
            choices[unique] = game
        choice, ok = QInputDialog.getItem(
            self, "Juntar com outro jogo",
            f"\"{app_name}\" é o mesmo jogo que:", list(choices), 0, False)
        if not ok:
            return
        reply = QMessageBox.question(
            self, "Juntar jogos",
            f"Juntar \"{app_name}\" com \"{choice}\"?\n\n"
            f"As horas e as sessões dos dois serão somadas em \"{choices[choice]['title']}\". "
            "Não dá para separar depois.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply == QMessageBox.Yes:
            self._join(app_id, choices[choice]["target"])

    def _join(self, app_id, target):
        self.tracker.join_game(app_id, target)
        self._refresh_games()

    def _refresh_games(self):
        self.tracker.reload_apps()
        self.refresh_list()
        self.detection_tab.refresh()
        self.calendar_tab.refresh_data()

    def label_handler(self, app_id):
        app = next((a for a in load_apps() if a['id'] == app_id), None)
        if app is None:
            return
        label, ok = QInputDialog.getText(
            self, "Etiqueta",
            f"Texto ao lado de \"{app['name']}\", para diferenciar itens com o mesmo nome:",
            text=app.get('label') or "")
        if ok:
            self.tracker.flush_now()
            set_label(app_id, label)
            self._refresh_games()

    def separate_handler(self, app_id):
        apps = load_apps()
        app = next((a for a in apps if a['id'] == app_id), None)
        if app is None:
            return
        same_name = sum(a['name'].strip().lower() == app['name'].strip().lower() for a in apps)
        label, ok = QInputDialog.getText(
            self, "Nova contagem",
            f"Cria outro item \"{app['name']}\", começando do zero. As próximas partidas contam nele, "
            f"e \"{display_name(app)}\" fica pausado com as horas de hoje.\n\nEtiqueta do novo item:",
            text=f"{same_name + 1}ª vez")
        if ok:
            self.tracker.flush_now()
            start_separate(app_id, label)
            self._refresh_games()

    def activate_handler(self, app_id):
        self.tracker.flush_now()
        set_active(app_id)
        self._refresh_games()

    def suggestion_handler(self, app_id, other_name, same):
        if same:
            self._join(app_id, other_name)
        else:
            dismiss_suggestion(app_id)
            self.tracker.reload_apps()
            self.refresh_list()

    def count_from_zero_handler(self, app_id, from_zero):
        self.tracker.flush_now()
        set_count_from_zero(app_id, from_zero)
        self.tracker.reload_apps()
        self.refresh_list()

    def remove_app_handler(self, app_id, app_name):
        box = QMessageBox(
            QMessageBox.Question, "Remover app",
            f"Remover \"{app_name}\" da lista?\n\nAs sessões continuam no histórico e no Calendário.",
            QMessageBox.Yes | QMessageBox.No, self)
        box.setDefaultButton(QMessageBox.No)
        from_zero = QCheckBox("Se este jogo voltar à lista, começar a contar do zero")
        box.setCheckBox(from_zero)
        if box.exec_() == QMessageBox.Yes:
            self.tracker.flush_now()
            remove_app(app_id, restart_from_zero=from_zero.isChecked())
            self.tracker.reload_apps()
            self.refresh_list()

    def link_exe_handler(self, app_id, app_name):
        file_path, _ = QFileDialog.getOpenFileName(
            self, f"Selecionar executável para {app_name}", "", "Executables (*.exe)"
        )
        if file_path:
            existing = find_app_by_path(file_path)
            if existing is not None and existing['id'] != app_id:
                QMessageBox.information(
                    self, "Executável em uso",
                    f"Este executável já está vinculado a \"{existing['name']}\". "
                    "Remova esse item antes, senão os dois contariam o mesmo tempo."
                )
                return
            if self._offer_emulators_tab(file_path):
                return
            self.tracker.flush_now()
            os.makedirs(CACHE_DIR, exist_ok=True)
            icon_save_path = icon_cache_path(file_path)
            extracted = extract_icon(file_path, icon_save_path)
            update_app_path(app_id, file_path, icon_save_path if extracted else None)
            self.tracker.reload_apps()
            self.refresh_list()

    def open_game_sessions(self, app_data):
        dlg = GameSessionsDialog(app_data, tracker_ref=self.tracker, parent=self)
        if dlg.exec_() == GameSessionsDialog.Accepted and dlg.selected_date:
            self.calendar_tab.jump_to_date(dlg.selected_date)
            self.tabs.setCurrentWidget(self.calendar_tab)

    def open_recovery_dialog(self):
        self.tracker.flush_now()
        dialog = RecoveryDialog(self)
        if dialog.exec_() == RecoveryDialog.Accepted:
            self.tracker.reload_apps()
            self.refresh_list()

    def on_time_update(self, app_id, total_seconds):
        if app_id in self.widgets:
            self.widgets[app_id].update_time(total_seconds)

    def start_update_check(self):
        if self._update_thread is not None and self._update_thread.isRunning():
            return
        self._update_thread = UpdateCheckThread(self)
        self._update_thread.update_found.connect(self._on_update_found)
        self._update_thread.start()

    def _on_update_found(self, info):
        self._update_url = info.get("url", "")
        tag = info.get("tag", info.get("version", ""))
        self.update_label.setText(f"Nova versão disponível: {tag}")
        self.update_banner.show()

    def _open_update_url(self):
        if self._update_url:
            QDesktopServices.openUrl(QUrl(self._update_url))

    def _show_storage_notices(self):
        for message in pop_storage_notices():
            self.tray_icon.showMessage(
                "FlingerinoTracker", message, QSystemTrayIcon.Warning, 10000
            )

    def shutdown(self):
        """Save everything and end background threads. Safe to call twice."""
        self.tracker.stop()
        self.calendar_tab.stop_import()
        for dialog in self.findChildren(RecoveryDialog):
            dialog.stop_scan()
        if self._update_thread is not None:
            self._update_thread.wait(6000)

    def quit_app(self):
        self._quitting = True
        self.shutdown()
        self.tray_icon.hide()
        QApplication.quit()

    def on_session_ending(self, _manager=None):
        """Windows is logging off or shutting down: save and do not block it."""
        self._session_ending = True
        try:
            self.tracker.flush_now()
        except Exception:
            logging.exception("Could not save data before Windows shutdown")
        # Another program may still cancel the shutdown; then keep running
        QTimer.singleShot(5000, self._reset_session_ending)

    def _reset_session_ending(self):
        self._session_ending = False

    def closeEvent(self, event):
        if self._quitting or self._session_ending:
            event.accept()
        else:
            event.ignore()
            self.hide_to_tray()
