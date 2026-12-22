from html import escape

import qtawesome as qta
from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QButtonGroup, QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton,
    QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

from core.i18n import t
from domain.models import Lyrics
from ui import theme
from ui.components.chip import Chip
from ui.components.drop_queue_container import DroppableQueueContainer
from ui.components.queue_widgets import ImprovedQueueItem
from ui.components.section_feed import CardsSection, CompactSection
from ui.components.switch import Switch

PANEL_WIDTH = 420
QUEUE_BATCH = 40
QUEUE_LOOKAHEAD_PX = 400
TAB_QUEUE, TAB_LYRICS, TAB_SIMILAR = range(3)


def _tab_labels() -> tuple[str, str, str]:
    return (t("queue.tab.up_next"), t("queue.tab.lyrics"), t("queue.tab.similar"))

_ICON_BUTTON = """
    QPushButton { border: none; border-radius: 14px; background: transparent; }
    QPushButton:hover { background: %s; }
"""


def _tab_qss() -> str:
    return f"""
        QPushButton {{ background: transparent; color: {theme.TEXT_SECONDARY}; border: none;
                      border-bottom: 2px solid transparent; padding: 14px 4px; font-size: 12px;
                      font-weight: 600; }}
        QPushButton:hover {{ color: {theme.TEXT}; }}
        QPushButton:checked {{ color: {theme.TEXT}; border-bottom: 2px solid {theme.TEXT}; }}
    """


LYRICS_TEXT_WIDTH = PANEL_WIDTH - 32 - 44
LYRICS_FONT_PX = 17
LYRICS_ACTIVE_FONT_PX = 19
# translation reads bigger than the original: it is the line most people follow
LYRICS_TRANSLATION_FONT_PX = 18
LYRICS_ROMAJI_FONT_PX = 12
# gap between lyric groups that carry romaji or translation
LYRICS_GROUP_GAP_PX = 24


def _hint_qss() -> str:
    return f"color: {theme.TEXT_MUTED}; font-size: 13px; padding: 40px 12px;"


def _song_key(song):
    return (song.get("videoId"), song.get("title"))


# one block per part
def _block(html: str, style: str, gap: int = 0) -> str:
    # double quotes would close the style attribute
    family = theme.reading_font_family().replace('"', "'")
    font = f"font-family: {family}; " if family else ""
    return f'<div style="margin-top: {gap}px; line-height: 120%; {font}{style}">{html}</div>'


# romaji small and muted, translation larger and brighter than the rest
def _extra_lines(romanization: str, translation: str, active: bool) -> str:
    html = ""
    if romanization:
        html += _block(escape(romanization),
                       f"color: {theme.TEXT_MUTED}; font-size: {LYRICS_ROMAJI_FONT_PX}px; font-weight: 400;", 3)
    if translation:
        color = theme.TEXT if active else theme.TEXT_SECONDARY
        html += _block(escape(translation),
                       f"color: {color}; font-size: {LYRICS_TRANSLATION_FONT_PX}px; font-weight: 600;", 6)
    return html


class SidePanel(QWidget):
    queue_item_activated = Signal(int)
    queue_item_removed = Signal(int)
    queue_item_moved = Signal(int, int)
    clear_requested = Signal()
    save_requested = Signal()
    auto_queue_toggled = Signal(bool)
    translate_toggled = Signal(bool)

    similar_tab_opened = Signal()
    similar_item_chosen = Signal(dict)
    similar_add_next = Signal(dict)
    similar_add_queue = Signal(dict)
    similar_add_playlist = Signal(dict)
    similar_collection_action = Signal(str, dict)
    similar_item_hovered = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("right_panel")
        self.setFixedWidth(PANEL_WIDTH)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._stack = QStackedWidget()
        self._stack.addWidget(self._build_queue_tab())
        self._stack.addWidget(self._build_lyrics_tab())
        self._stack.addWidget(self._build_similar_tab())
        layout.addWidget(self._build_tab_row())
        layout.addWidget(self._stack, stretch=1)

    def _build_tab_row(self):
        row = QWidget()
        row.setObjectName("tab_row")
        row.setStyleSheet(f"#tab_row {{ border-bottom: 1px solid {theme.BORDER}; }}")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(16, 6, 16, 0)
        layout.setSpacing(0)
        self._tab_group = QButtonGroup(self)
        self._tab_group.setExclusive(True)
        for index, label in enumerate(_tab_labels()):
            button = QPushButton(label.upper())
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            button.setStyleSheet(_tab_qss())
            button.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            self._tab_group.addButton(button, index)
            layout.addWidget(button, stretch=1)
        self._tab_group.button(TAB_QUEUE).setChecked(True)
        self._tab_group.idClicked.connect(self._select_tab)
        return row

    def _select_tab(self, index):
        self._tab_group.button(index).setChecked(True)
        self._stack.setCurrentIndex(index)
        if index == TAB_SIMILAR:
            self.similar_tab_opened.emit()

    def set_translate(self, enabled: bool) -> None:
        self._translate_button.blockSignals(True)
        self._translate_button.setChecked(enabled)
        self._translate_button.blockSignals(False)

    def _on_translate_clicked(self, checked: bool) -> None:
        # Chip restyles only through setChecked, not on a user click
        self._translate_button.setChecked(checked)
        self.translate_toggled.emit(checked)

    def set_auto_queue(self, enabled: bool) -> None:
        self._auto_queue_switch.blockSignals(True)
        self._auto_queue_switch.setChecked(enabled)
        self._auto_queue_switch.blockSignals(False)

    def current_tab(self):
        return self._stack.currentIndex()

    def is_similar_tab_active(self):
        return self.current_tab() == TAB_SIMILAR

    def _build_queue_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(16, 12, 16, 8)
        layout.setSpacing(12)

        header = QHBoxLayout()
        title = QLabel(t("queue.title"))
        title.setStyleSheet("font-weight: bold; font-size: 14px;")
        self._queue_count = QLabel("(0)")
        self._queue_count.setStyleSheet(f"color: {theme.TEXT_SECONDARY}; font-size: 12px;")
        header.addWidget(title)
        header.addWidget(self._queue_count)
        header.addStretch()
        header.addWidget(self._icon_button("fa5s.save", t("queue.save"),
                                           theme.overlay(0.15), self.save_requested.emit))
        header.addWidget(self._icon_button("fa5s.broom", t("queue.clear"),
                                           theme.accent_soft(0.2), self.clear_requested.emit))
        layout.addLayout(header)

        auto_row = QHBoxLayout()
        auto_label = QLabel(t("queue.autoplay"))
        auto_label.setStyleSheet(f"color: {theme.TEXT_SECONDARY}; font-size: 12px;")
        self._auto_queue_switch = Switch(True)
        self._auto_queue_switch.toggled.connect(self.auto_queue_toggled)
        auto_row.addWidget(auto_label)
        auto_row.addStretch()
        auto_row.addWidget(self._auto_queue_switch)
        layout.addLayout(auto_row)

        self._queue_scroll = QScrollArea()
        self._queue_scroll.setWidgetResizable(True)
        self._queue_scroll.setFrameShape(QFrame.NoFrame)
        self._queue_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        container = DroppableQueueContainer()
        container.item_dropped.connect(self.queue_item_moved)
        self._queue_layout = QVBoxLayout(container)
        self._queue_layout.setContentsMargins(0, 0, 0, 0)
        self._queue_layout.setSpacing(4)
        self._queue_layout.addStretch()
        self._queue_scroll.setWidget(container)
        self._queue_scroll.verticalScrollBar().valueChanged.connect(self._on_queue_scrolled)
        self._queue_songs = []
        self._queue_ids = []
        self._queue_current = -1
        self._queue_built = 0
        self._queue_dirty = False
        self._queue_thumbnails = None
        layout.addWidget(self._queue_scroll, stretch=10)
        return tab

    @staticmethod
    def _icon_button(icon, tooltip, hover, on_click):
        button = QPushButton()
        button.setIcon(qta.icon(icon, color=theme.TEXT))
        button.setToolTip(tooltip)
        button.setFixedSize(28, 28)
        button.setStyleSheet(_ICON_BUTTON % hover)
        button.clicked.connect(on_click)
        return button

    def set_queue(self, songs, current_index, thumbnails):
        previous_current = self._queue_current
        self._queue_songs = list(songs)
        self._queue_current = current_index
        self._queue_thumbnails = thumbnails
        self._queue_count.setText(f"({len(songs)})")
        if not self.isVisible():
            self._queue_dirty = True
            return
        self._render_queue(previous_current)

    def _render_queue(self, previous_current):
        ids = [_song_key(s) for s in self._queue_songs]
        rendered = self._queue_ids
        appended_only = not self._queue_dirty and ids[:len(rendered)] == rendered
        self._queue_dirty = False
        self._queue_ids = ids
        if not appended_only:
            self._clear_queue_items()
        self._build_queue_items(max(QUEUE_BATCH, self._queue_current + QUEUE_BATCH // 2 + 1))
        if appended_only:
            self._mark_current(previous_current, self._queue_current)
        if 0 <= self._queue_current < len(self._queue_songs) and (not appended_only or previous_current != self._queue_current):
            QTimer.singleShot(100, self, lambda: self._scroll_to(self._queue_current))

    def release_queue(self):
        self._clear_queue_items()
        self._queue_ids = []
        self._queue_dirty = True

    def _clear_queue_items(self):
        while self._queue_layout.count() > 1:
            widget = self._queue_layout.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self._queue_built = 0

    def _build_queue_items(self, limit):
        limit = min(limit, len(self._queue_songs))
        while self._queue_built < limit:
            index = self._queue_built
            item = ImprovedQueueItem(self._queue_songs[index], index, index == self._queue_current, self._queue_thumbnails)
            item.play_clicked.connect(self.queue_item_activated)
            item.remove_clicked.connect(self.queue_item_removed)
            # before the trailing stretch: a stale index leaves the item parented to nothing
            self._queue_layout.insertWidget(max(0, self._queue_layout.count() - 1), item)
            self._queue_built += 1

    def _mark_current(self, old, new):
        for index, current in ((old, False), (new, True)):
            if 0 <= index < self._queue_built:
                widget = self._queue_layout.itemAt(index).widget()
                if widget is not None:
                    widget.set_current(current)

    def _on_queue_scrolled(self, value):
        # clearing rows moves the scrollbar; don't rebuild a released or hidden queue
        if self._queue_dirty or not self.isVisible():
            return
        bar = self._queue_scroll.verticalScrollBar()
        if self._queue_built < len(self._queue_songs) and value >= bar.maximum() - QUEUE_LOOKAHEAD_PX:
            self._build_queue_items(self._queue_built + QUEUE_BATCH)

    def showEvent(self, event):
        super().showEvent(event)
        if self._queue_dirty:
            self._render_queue(self._queue_current)

    def _scroll_to(self, index):
        if self._queue_dirty or not self.isVisible():
            return
        if index >= self._queue_built:
            self._build_queue_items(index + 1)
        if 0 <= index < self._queue_layout.count() - 1:
            widget = self._queue_layout.itemAt(index).widget()
            if widget is not None:
                self._queue_scroll.ensureWidgetVisible(widget)

    def _build_lyrics_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(16, 12, 16, 8)
        bar = QHBoxLayout()
        bar.addStretch()
        self._translate_button = Chip(t("queue.lyrics.translate"))
        self._translate_button.clicked.connect(self._on_translate_clicked)
        bar.addWidget(self._translate_button)
        layout.addLayout(bar)
        self._lyrics = QListWidget()
        self._lyrics.setObjectName("lyrics_list")
        self._lyrics.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._lyrics.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self._lyrics.setWordWrap(True)
        self._lyrics.setTextElideMode(Qt.ElideNone)
        self._lyrics.setResizeMode(QListWidget.Adjust)
        self._lyrics.setUniformItemSizes(False)
        self._lyrics.setSpacing(2)
        layout.addWidget(self._lyrics)
        self._lyrics_credit = QLabel()
        self._lyrics_credit.setAlignment(Qt.AlignCenter)
        self._lyrics_credit.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px; padding-top: 4px;")
        self._lyrics_credit.hide()
        layout.addWidget(self._lyrics_credit)
        self._lyric_words = {}
        self._lyric_sung = {}
        self._lyric_active = -1
        self._lyric_romanization = {}
        self._lyric_translation = {}
        self._plain_lines = {}
        self._plain_active = -1
        return tab

    def set_lyrics(self, lyrics: Lyrics):
        if not lyrics.word_synced:
            self._set_lyrics_plain(lyrics)
        else:
            self._reset_lyrics()
            font = QFont()
            font.setPixelSize(LYRICS_FONT_PX)
            font.setWeight(QFont.Bold)
            for index, line in enumerate(lyrics.lines):
                item = QListWidgetItem()
                item.setFlags(Qt.ItemIsEnabled)
                self._lyrics.addItem(item)
                label = QLabel()
                label.setWordWrap(True)
                label.setTextFormat(Qt.RichText)
                label.setAlignment(Qt.AlignCenter)
                label.setFixedWidth(LYRICS_TEXT_WIDTH)
                label.setStyleSheet("background: transparent;")
                label.setFont(font)
                self._lyric_words[index] = (label, line.words)
                self._lyric_romanization[index] = line.romanization
                self._lyric_translation[index] = line.translation
                self._render_lyric(index, lit=0, active=False)
                gap = LYRICS_GROUP_GAP_PX if line.romanization or line.translation else 16
                item.setSizeHint(QSize(LYRICS_TEXT_WIDTH, label.heightForWidth(LYRICS_TEXT_WIDTH) + gap))
                self._lyrics.setItemWidget(item, label)
        translator = "Apple Music" if lyrics.translation_lang else "Unison"
        credit = ("queue.lyrics.credit_translated" if any(line.translation for line in lyrics.lines)
                  else "queue.lyrics.credit")
        self._lyrics_credit.setText(t(credit, source=lyrics.source, translator=translator) if lyrics.source else "")
        self._lyrics_credit.setVisible(bool(lyrics.source))

    def _set_lyrics_plain(self, lyrics: Lyrics):
        self._reset_lyrics()
        self._lyrics_credit.hide()
        for line in lyrics.lines:
            item = QListWidgetItem()
            item.setTextAlignment(Qt.AlignCenter)
            self._lyrics.addItem(item)
            if not line.romanization and not line.translation:
                item.setText(line.text)
                continue
            label = QLabel()
            label.setWordWrap(True)
            label.setTextFormat(Qt.RichText)
            label.setAlignment(Qt.AlignCenter)
            label.setFixedWidth(LYRICS_TEXT_WIDTH)
            label.setStyleSheet("background: transparent;")
            index = self._lyrics.count() - 1
            self._plain_lines[index] = (label, line)
            # sized while active: the bigger font must fit when the line lights up
            self._render_plain(index, active=True)
            item.setSizeHint(QSize(LYRICS_TEXT_WIDTH, label.heightForWidth(LYRICS_TEXT_WIDTH) + LYRICS_GROUP_GAP_PX))
            self._render_plain(index, active=False)
            self._lyrics.setItemWidget(item, label)

    def _reset_lyrics(self):
        self._lyrics.clear()
        self._lyric_words = {}
        self._lyric_sung = {}
        self._lyric_active = -1
        self._lyric_romanization = {}
        self._lyric_translation = {}
        self._plain_lines = {}
        self._plain_active = -1

    # item widgets ignore the list's selected style, so romanized lines light themselves up
    def _render_plain(self, index, active):
        label, line = self._plain_lines[index]
        color, size = (theme.CHIP_CHECKED, LYRICS_ACTIVE_FONT_PX) if active else (theme.TEXT_MUTED, LYRICS_FONT_PX)
        html = _block(escape(line.text), f"color: {color}; font-size: {size}px; font-weight: 700;")
        label.setText(html + _extra_lines(line.romanization, line.translation, active))

    def set_lyrics_lines(self, lines):
        self._reset_lyrics()
        self._lyrics_credit.hide()
        for line in lines:
            item = QListWidgetItem(line)
            item.setTextAlignment(Qt.AlignCenter)
            self._lyrics.addItem(item)

    def set_lyrics_message(self, message, focus=False):
        self.set_lyrics_lines([message])
        if focus:
            self._select_tab(TAB_LYRICS)

    def highlight_lyric(self, index):
        if index != self._plain_active:
            if self._plain_active in self._plain_lines:
                self._render_plain(self._plain_active, active=False)
            if index in self._plain_lines:
                self._render_plain(index, active=True)
            self._plain_active = index
        if 0 <= index < self._lyrics.count():
            self._lyrics.setCurrentRow(index)
            self._lyrics.scrollToItem(self._lyrics.item(index), QListWidget.PositionAtCenter)

    def set_lyric_progress(self, index, current_ms):
        entry = self._lyric_words.get(index)
        if entry is None:
            return
        if index != self._lyric_active:
            previous = self._lyric_active
            self._lyric_active = index
            if previous in self._lyric_words:
                self._render_lyric(previous, lit=0, active=False)
            self._lyric_sung.pop(index, None)
        lit = sum(1 for word in entry[1] if word.start_ms <= current_ms)
        if self._lyric_sung.get(index) != lit:
            self._lyric_sung[index] = lit
            self._render_lyric(index, lit=lit, active=True)

    def _render_lyric(self, index, lit, active):
        label, words = self._lyric_words[index]
        dim = theme.TEXT_SECONDARY if active else theme.TEXT_MUTED
        html = "".join(
            f'<span style="color:{theme.CHIP_CHECKED if position < lit else dim}">{escape(word.text)}</span>'
            for position, word in enumerate(words))
        # the app stylesheet overrides the label font, so the size goes in the html
        html = _block(html.replace("  ", "&nbsp; "), f"font-size: {LYRICS_FONT_PX}px; font-weight: 700;")
        html += _extra_lines(self._lyric_romanization.get(index, ""), self._lyric_translation.get(index, ""), active)
        label.setText(html)

    def _build_similar_tab(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content = QWidget()
        self._similar_layout = QVBoxLayout(content)
        self._similar_layout.setContentsMargins(16, 16, 16, 24)
        self._similar_layout.setSpacing(28)
        self._similar_layout.addStretch()
        scroll.setWidget(content)
        self._similar_scroll = scroll
        return scroll

    def _clear_similar(self):
        while self._similar_layout.count() > 1:
            widget = self._similar_layout.takeAt(0).widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def set_similar_message(self, text):
        self._clear_similar()
        label = QLabel(text)
        label.setAlignment(Qt.AlignCenter)
        label.setWordWrap(True)
        label.setStyleSheet(_hint_qss())
        self._similar_layout.insertWidget(0, label)

    def set_similar_loading(self):
        self.set_similar_message(t("queue.similar.loading"))

    def clear_similar(self):
        self._clear_similar()

    def set_similar(self, related, thumbnails):
        self._clear_similar()
        sections = []
        if related.get("songs"):
            songs = CompactSection(t("queue.similar.songs"), related["songs"], thumbnails,
                                   columns=1, rows=4, play_all=False, peek=36, title_px=16)
            songs.item_clicked.connect(self.similar_item_chosen)
            songs.add_next_clicked.connect(self.similar_add_next)
            songs.add_queue_clicked.connect(self.similar_add_queue)
            songs.add_playlist_clicked.connect(self.similar_add_playlist)
            songs.item_hovered.connect(self.similar_item_hovered)
            sections.append(songs)
        for key, title, size in (("playlists", t("queue.similar.playlists"), 150),
                                 ("artists", t("queue.similar.artists"), 130)):
            if related.get(key):
                cards = CardsSection(title, related[key], thumbnails, card_size=size, title_px=16)
                cards.item_clicked.connect(self.similar_item_chosen)
                cards.collection_action_requested.connect(self.similar_collection_action)
                sections.append(cards)
        if not sections:
            self.set_similar_message(t("queue.similar.empty"))
            return
        for position, section in enumerate(sections):
            self._similar_layout.insertWidget(position, section)
            section.show()
        self._similar_scroll.verticalScrollBar().setValue(0)
