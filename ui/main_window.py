from __future__ import annotations

import qtawesome as qta
from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QKeySequence, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QSplitter, QSystemTrayIcon, QVBoxLayout, QWidget

from core.config import APP_NAME
from core.i18n import t
from domain.models import format_seconds
from ui import motion, theme
from ui.components import dialogs
from ui.components.backdrops import SCENES
from ui.components.album_panel import AlbumPanel
from ui.components.artist_panel import ArtistPanel
from ui.components.explore_panel import ExplorePanel
from ui.components.home_panel import HomePanel
from ui.components.library_browser import LibraryBrowserPanel
from ui.components.now_playing_panel import NowPlayingPanel
from ui.components.player_panel import PlayerPanel
from ui.components.save_to_playlist_dialog import SaveToPlaylistDialog
from ui.components.search_panel import SearchPanel
from ui.components.side_panel import SidePanel
from ui.components.sidebar import Sidebar
from ui.components.toast import Toast
from ui.components.update_banner import UpdateBanner
from ui.components.top_bar import TopBar
from ui.components.track_actions import menu_qss
from ui.imaging import scale_cover
from ui.styles import app_stylesheet

SPINNER_FRAMES = 12
SEEK_STEP_MS = 5000
VOLUME_STEP = 5
SPINNER_MS = 70


# built on use: the language is only known after startup
def _view_nav_labels() -> dict:
    return {"home": t("main.nav.home"), "explore": t("main.nav.explore"), "search": "",
            "library": t("main.nav.library"), "artist": "", "album": ""}


class MainWindow(QWidget):
    search_submitted = Signal(str)
    explore_requested = Signal()
    home_requested = Signal()
    library_requested = Signal()

    view_shown = Signal(str)
    login_requested = Signal()
    settings_requested = Signal()
    logout_requested = Signal()
    channel_requested = Signal()
    presence_changed = Signal(bool)
    like_clicked = Signal()
    history_removed = Signal(str)
    history_cleared = Signal()
    search_typed = Signal(str)
    sidebar_expanded = Signal(bool)
    now_artist_clicked = Signal()
    now_album_clicked = Signal()

    play_pause_clicked = Signal()
    next_clicked = Signal()
    previous_clicked = Signal()
    loop_clicked = Signal()
    shuffle_clicked = Signal()
    seek_requested = Signal(float)
    seek_by_requested = Signal(int)
    volume_changed = Signal(int)

    save_to_playlist_requested = Signal(dict)
    collection_action_requested = Signal(str, dict)
    queue_clear_confirmed = Signal()
    queue_save_requested = Signal(str)

    def __init__(self, thumbnails, app_icon):
        super().__init__()
        self.thumbnails = thumbnails
        self._app_icon = app_icon
        self._logged_in = False
        self._view = "home"
        self._presented = False
        self._close_to_tray = True

        self.setWindowIcon(app_icon)
        self.setWindowTitle(APP_NAME)
        # before any child exists: set late, qt re-polishes every widget (~0.5 s)
        theme.load_fonts()
        backdrop = SCENES.get(theme.current())
        self.setStyleSheet(app_stylesheet() + ("QWidget { background-color: transparent; }" if backdrop else ""))
        self._load_icons()
        self._is_playing = False
        self._total_s = 0
        self._loading = False
        self._spinner_frames: list | None = None
        self._spinner_frame = 0
        self._spinner = QTimer(self)
        self._spinner.setInterval(SPINNER_MS)
        self._spinner.timeout.connect(self._spin)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        outer.addWidget(self._build_top_bar())

        self._split = split = QSplitter(Qt.Horizontal)
        split.setHandleWidth(1)
        split.addWidget(self._build_sidebar())
        split.addWidget(self._build_center())
        self.side_panel = SidePanel()
        self.side_panel.hide()
        self.side_panel.clear_requested.connect(self._confirm_clear_queue)
        self.side_panel.save_requested.connect(self._prompt_queue_name)
        split.addWidget(self.side_panel)
        split.setSizes([90, 800, 280])
        self._relay_playlist_requests()
        outer.addWidget(split, stretch=1)

        outer.addWidget(self._build_player_bar())

        self._toast = Toast(self)
        self.update_banner = UpdateBanner(self)
        self._setup_shortcuts()
        self._setup_tray()
        if backdrop:
            self._backdrop = backdrop(self)
            self._place_backdrop()

    def _place_backdrop(self):
        self._backdrop.setGeometry(self.rect())
        self._backdrop.lower()

    def _load_icons(self):
        icon = qta.icon
        self.icons = {
            "play": icon("fa5s.play", color=theme.BUTTON_TEXT),
            "pause": icon("fa5s.pause", color=theme.BUTTON_TEXT),
            "next": icon("fa5s.step-forward", color=theme.TEXT),
            "prev": icon("fa5s.step-backward", color=theme.TEXT),
            "volume": icon("fa5s.volume-up", color=theme.TEXT),
            "search": icon("fa5s.search", color=theme.TEXT),
            "login": icon("fa5s.user-circle", color=theme.TEXT),
            "login_active": icon("fa5s.user-circle", color=theme.ACCENT),
            "loop_off": icon("fa5s.sync-alt", color=theme.TEXT_MUTED),
            "loop_queue": icon("fa5s.sync-alt", color=theme.ACCENT),
            "loop_song": icon("fa5s.redo", color=theme.ACCENT),
            "home": icon("fa5s.home", color=theme.TEXT),
            "library": icon("fa5s.music", color=theme.TEXT),
            "explore": icon("fa5s.compass", color=theme.TEXT),
        }

    def _build_top_bar(self):
        self.top_bar = TopBar(self.icons["search"], self.icons["login"], self.icons["login_active"])
        self.top_bar.search_box.returnPressed.connect(self._submit_search)
        self.top_bar.search_requested.connect(self._submit_search)
        self.top_bar.history.chosen.connect(self._search_from_history)
        self.top_bar.history.removed.connect(self.history_removed)
        self.top_bar.history.cleared.connect(self.history_cleared)
        self.top_bar.history.typed.connect(self.search_typed)
        self.top_bar.login_requested.connect(self.account_action)
        self.top_bar.settings_requested.connect(self.settings_requested)
        self.top_bar.menu_toggled.connect(self._on_menu_toggled)
        return self.top_bar

    def _build_sidebar(self):
        self.sidebar = Sidebar({
            "home": self.icons["home"], "explore": self.icons["explore"],
            "library": self.icons["library"],
        })
        self.sidebar.home_requested.connect(self.home_requested)
        self.sidebar.explore_requested.connect(self.explore_requested)
        self.sidebar.library_requested.connect(self.library_requested)
        self.sidebar.rail.playlist_chosen.connect(lambda _p: self.top_bar.menu_button.setChecked(False))
        return self.sidebar

    def _on_menu_toggled(self, expanded: bool) -> None:
        self.sidebar.set_expanded(expanded)
        # relayout now: the deferred pass can get lost
        self._split.refresh()
        self.sidebar_expanded.emit(expanded)

    def _build_center(self):
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.home_panel = HomePanel()
        self.explore_panel = ExplorePanel()
        self.search_panel = SearchPanel()
        self.library_browser = LibraryBrowserPanel()
        self.artist_panel = ArtistPanel()
        self.album_panel = AlbumPanel()
        self.now_playing_panel = NowPlayingPanel()
        self._pages = {"home": self.home_panel, "explore": self.explore_panel, "search": self.search_panel,
                       "library": self.library_browser, "artist": self.artist_panel, "album": self.album_panel}
        for panel in (*self._pages.values(), self.now_playing_panel):
            layout.addWidget(panel)
        for name, panel in self._pages.items():
            panel.setVisible(name == "home")
        self.now_playing_panel.hide()
        return container

    def _relay_playlist_requests(self):
        for signal in (self.home_panel.add_playlist_clicked, self.explore_panel.add_playlist_clicked,
                       self.search_panel.add_playlist_clicked, self.library_browser.song_add_playlist,
                       self.side_panel.similar_add_playlist, self.artist_panel.add_playlist_clicked,
                       self.album_panel.add_playlist_clicked):
            signal.connect(self.save_to_playlist_requested)
        for signal in (self.home_panel.collection_action_requested, self.explore_panel.collection_action_requested,
                       self.artist_panel.collection_action_requested, self.album_panel.collection_action_requested,
                       self.side_panel.similar_collection_action):
            signal.connect(self.collection_action_requested)

    def _build_player_bar(self):
        self.player_panel = PlayerPanel({
            "play": self.icons["play"], "pause": self.icons["pause"],
            "next": self.icons["next"], "prev": self.icons["prev"],
            "volume": self.icons["volume"],
            "loop_off": self.icons["loop_off"],
        })
        self.player_panel.cover_label.setPixmap(self.icons["library"].pixmap(56, 56))
        self.player_panel.expand_clicked.connect(self.toggle_now_playing)
        self.player_panel.like_clicked.connect(self.like_clicked)
        self.player_panel.artist_clicked.connect(self.now_artist_clicked)
        self.player_panel.album_clicked.connect(self.now_album_clicked)
        self.player_panel.prev_button.clicked.connect(self.previous_clicked)
        self.player_panel.play_button.clicked.connect(self.play_pause_clicked)
        self.player_panel.next_button.clicked.connect(self.next_clicked)
        self.player_panel.loop_button.clicked.connect(self.loop_clicked)
        self.player_panel.shuffle_button.clicked.connect(self.shuffle_clicked)
        progress = self.player_panel.progress_slider
        # preview while dragging, seek once on release: a seek per pixel stutters the audio
        progress.sliderMoved.connect(self._preview_seek)
        progress.sliderReleased.connect(lambda: self.seek_requested.emit(progress.value() / 1000.0))
        progress.hover_text = lambda fraction: format_seconds(int(fraction * self._total_s))
        self.player_panel.volume_slider.valueChanged.connect(self.volume_changed)
        self.player_panel.hide()
        return self.player_panel

    def _setup_shortcuts(self):
        quit_action = QAction(t("main.exit"), self)
        quit_action.setShortcut(QKeySequence("Ctrl+Q"))
        quit_action.triggered.connect(QApplication.instance().quit)
        self.addAction(quit_action)
        panel = self.player_panel
        volume = panel.volume_slider
        for keys, slot in (
            ("Space", self.play_pause_clicked.emit),
            ("Right", lambda: self.seek_by_requested.emit(SEEK_STEP_MS)),
            ("Left", lambda: self.seek_by_requested.emit(-SEEK_STEP_MS)),
            ("Ctrl+Right", self.next_clicked.emit),
            ("Ctrl+Left", self.previous_clicked.emit),
            ("Up", lambda: volume.setValue(volume.value() + VOLUME_STEP)),
            ("Down", lambda: volume.setValue(volume.value() - VOLUME_STEP)),
            ("M", panel.toggle_mute),
            ("Ctrl+F", self._focus_search),
        ):
            action = QAction(self)
            action.setShortcut(QKeySequence(keys))
            action.triggered.connect(slot)
            self.addAction(action)

    def _focus_search(self) -> None:
        box = self.top_bar.search_box
        box.setFocus(Qt.ShortcutFocusReason)
        box.selectAll()

    def _preview_seek(self, value: int) -> None:
        self.player_panel.time_label.setText(format_seconds(int(value / 1000 * self._total_s)))

    def _setup_tray(self):
        self.tray_icon = QSystemTrayIcon(self._app_icon, self)
        self.tray_icon.setToolTip(APP_NAME)
        menu = QMenu(self)
        menu.addAction(t("main.tray.show")).triggered.connect(self.bring_to_front)
        menu.addSeparator()
        self._tray_play_action = menu.addAction(t("main.tray.play"))
        self._tray_play_action.triggered.connect(self.play_pause_clicked)
        menu.addAction(self.icons["prev"], t("main.tray.previous")).triggered.connect(self.previous_clicked)
        menu.addAction(self.icons["next"], t("main.tray.next")).triggered.connect(self.next_clicked)
        menu.addSeparator()
        menu.addAction(t("main.exit")).triggered.connect(QApplication.instance().quit)
        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.bring_to_front()
            self.home_requested.emit()

    def bring_to_front(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def notify(self, title: str, message: str) -> None:
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray_icon.showMessage(title, message, QSystemTrayIcon.MessageIcon.NoIcon, 4000)

    def set_close_to_tray(self, enabled: bool) -> None:
        self._close_to_tray = enabled

    def closeEvent(self, event):
        if self._close_to_tray and QSystemTrayIcon.isSystemTrayAvailable():
            event.ignore()
            self.hide()
            self.tray_icon.showMessage(t("main.tray.minimized_title"), t("main.tray.minimized_message"),
                                       QSystemTrayIcon.MessageIcon.Information, 2000)
            return
        event.accept()
        QApplication.instance().quit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_backdrop"):
            self._place_backdrop()
        self._toast.reposition()
        self.update_banner.reposition()

    @property
    def is_presented(self) -> bool:
        return self.isVisible() and not self.isMinimized()

    def _emit_presence(self) -> None:
        presented = self.is_presented
        if presented != self._presented:
            self._presented = presented
            self.presence_changed.emit(presented)

    def showEvent(self, event):
        super().showEvent(event)
        self._emit_presence()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._emit_presence()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange:
            self._emit_presence()

    @property
    def current_view(self):
        return self._view

    def show_view(self, name):
        changed = name != self._view or not self._pages[name].isVisible()
        if changed:
            leaving = self._pages[self._view] if self._view in self._pages else None
            motion.fade_out_snapshot(leaving if leaving is not None and leaving.isVisible() else self.now_playing_panel)
        self._view = name
        for key, panel in self._pages.items():
            panel.setVisible(key == name)
        self.now_playing_panel.hide()
        self.side_panel.hide()
        self.player_panel.set_expanded(False)
        self.sidebar.set_active(_view_nav_labels()[name])
        self.view_shown.emit(name)

    def toggle_now_playing(self):
        if self.now_playing_panel.isVisible():
            self.show_view(self._view)
            return
        for panel in self._pages.values():
            panel.hide()
        self.now_playing_panel.show()
        self.side_panel.show()
        motion.fade_in(self.now_playing_panel)
        motion.fade_in(self.side_panel)
        self.player_panel.set_expanded(True)

    def set_search_history(self, items):
        self.top_bar.history.set_items(items)

    def set_search_suggestions(self, query, items):
        self.top_bar.history.set_suggestions(query, items)

    def _search_from_history(self, query):
        self.top_bar.search_box.setText(query)
        self._submit_search()
        self.top_bar.search_box.clearFocus()

    def _submit_search(self):
        text = self.top_bar.search_box.text().strip()
        if text:
            self.search_submitted.emit(text)

    def set_now_playing(self, title, artist, album="", artist_linked=False, album_linked=False):
        self.player_panel.song_label.setText(title)
        self.player_panel.set_meta(artist, album)
        self.player_panel.artist_label.set_linked(artist_linked)
        self.player_panel.album_label.set_linked(album_linked)
        self.player_panel.show()

    def set_liked(self, liked):
        self.player_panel.set_liked(liked, self._logged_in)

    def set_cover(self, pixmap: QPixmap | None):
        if pixmap is None or pixmap.isNull():
            self.player_panel.cover_label.setPixmap(self.icons["library"].pixmap(56, 56))
            self.now_playing_panel.set_cover(QPixmap())
            return
        self.player_panel.cover_label.setPixmap(scale_cover(pixmap, 56, self.devicePixelRatioF()))
        self.now_playing_panel.set_cover(pixmap)

    def set_playing(self, is_playing):
        self._is_playing = is_playing
        self.player_panel.set_playing(is_playing)
        if not self._loading:
            self.player_panel.play_button.setIcon(self.icons["pause"] if is_playing else self.icons["play"])
        self._tray_play_action.setText(t("main.tray.pause") if is_playing else t("main.tray.play"))

    def set_loading(self, loading: bool) -> None:
        if loading == self._loading:
            return
        self._loading = loading
        if not loading:
            self._spinner.stop()
            self.set_playing(self._is_playing)
            return
        if self._spinner_frames is None:
            # pre-rendered angles: the timer only runs while a track resolves
            self._spinner_frames = [qta.icon("fa5s.circle-notch", color=theme.BUTTON_TEXT,
                                             rotated=i * 360 // SPINNER_FRAMES) for i in range(SPINNER_FRAMES)]
        self._spinner_frame = 0
        self._spin()
        self._spinner.start()

    def _spin(self) -> None:
        self.player_panel.play_button.setIcon(self._spinner_frames[self._spinner_frame])
        self._spinner_frame = (self._spinner_frame + 1) % SPINNER_FRAMES

    def set_loop_mode(self, mode):
        icons = {0: self.icons["loop_off"], 1: self.icons["loop_queue"], 2: self.icons["loop_song"]}
        tips = {0: t("main.loop.off"), 1: t("main.loop.queue"), 2: t("main.loop.song")}
        self.player_panel.loop_button.setIcon(icons.get(mode, self.icons["loop_off"]))
        self.player_panel.loop_button.setToolTip(tips.get(mode, t("main.loop.default")))

    def set_progress(self, fraction):
        slider = self.player_panel.progress_slider
        if slider.isSliderDown():
            return
        slider.blockSignals(True)
        slider.setValue(int(fraction * 1000))
        slider.blockSignals(False)

    def set_time(self, current, total):
        self._total_s = total
        if self.player_panel.progress_slider.isSliderDown():
            self.player_panel.total_time_label.setText(format_seconds(total))
            return
        self.player_panel.time_label.setText(format_seconds(current))
        self.player_panel.total_time_label.setText(format_seconds(total))

    def reset_progress(self):
        self.set_progress(0)
        self.set_time(0, 0)

    @property
    def volume(self):
        return self.player_panel.volume_slider.value()

    def set_auth_state(self, logged_in):
        self._logged_in = logged_in
        self.top_bar.set_login_state(logged_in)
        self.player_panel.like_button.setEnabled(logged_in)

    def ask_relogin(self):
        return dialogs.confirm(self, t("main.relogin.title"), t("main.relogin.message"),
                               ok=t("main.relogin.ok"), cancel=t("main.relogin.cancel"))

    @property
    def logged_in(self) -> bool:
        return self._logged_in

    def account_action(self):
        if not self._logged_in:
            self.login_requested.emit()
            return
        menu = QMenu(self)
        menu.setStyleSheet(menu_qss())
        menu.addAction(qta.icon("fa5s.user-circle", color=theme.TEXT), t("main.account.channel")).triggered.connect(
            self.channel_requested)
        menu.addSeparator()
        menu.addAction(qta.icon("fa5s.sign-out-alt", color=theme.TEXT), t("main.account.logout")).triggered.connect(
            self._confirm_logout)
        self._show_account_menu(menu)

    def _show_account_menu(self, menu) -> None:
        pos = self.top_bar.login_button.mapToGlobal(self.top_bar.login_button.rect().bottomRight())
        pos.setX(pos.x() - menu.sizeHint().width())
        menu.exec(pos)

    def _confirm_logout(self) -> None:
        if dialogs.confirm(self, t("main.logout.title"), t("main.logout.message"), ok=t("main.logout.ok")):
            self.logout_requested.emit()

    def show_toast(self, level, text):
        self._toast.show_message(level, text)

    def _confirm_clear_queue(self):
        if dialogs.confirm(self, t("main.queue.clear_title"), t("main.queue.clear_message"),
                           ok=t("main.queue.clear_ok")):
            self.queue_clear_confirmed.emit()

    def _prompt_queue_name(self):
        title = dialogs.prompt_text(self, t("main.queue.save_title"), t("main.queue.save_label"),
                                    text=t("main.queue.default_name"), ok=t("main.queue.save_ok"),
                                    placeholder=t("main.queue.name_placeholder"))
        if title:
            self.queue_save_requested.emit(title)

    def copy_text(self, text):
        QApplication.clipboard().setText(text)

    def choose_playlist(self, targets):
        dialog = SaveToPlaylistDialog(targets, self.thumbnails, self)
        dialog.exec()
        return dialog.choice
