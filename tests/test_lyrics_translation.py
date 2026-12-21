import pytest

from domain.lyrics_parsing import parse_ttml
from domain.models import LyricLine, Lyrics
from infra.concurrency import TaskRunner
from infra.translation import UnisonTranslator
from services.lyrics_service import LyricsService
from tests.test_presenters import Rig

APPLE_TTML = (
    '<tt xmlns="http://www.w3.org/ns/ttml" xmlns:itunes="http://music.apple.com/lyric-ttml-internal">'
    '<head><metadata><iTunesMetadata xmlns="http://music.apple.com/lyric-ttml-internal"><translations>'
    '<translation type="subtitle" xml:lang="es"><text for="L1">Llamaré tu nombre</text></translation>'
    '</translations></iTunesMetadata></metadata></head><body><div>'
    '<p begin="1.0" end="4.0" itunes:key="L1">君の名前を呼ぶよ</p>'
    '<p begin="5.0" end="6.0" itunes:key="L2">夜</p>'
    '</div></body></tt>')


def test_apple_translations_become_line_translation_with_their_language():
    lyrics = parse_ttml(APPLE_TTML)
    first, second = lyrics.lines
    assert first.translation == "Llamaré tu nombre" and second.translation == ""
    assert lyrics.translation_lang == "es"


def test_lyrics_without_translations_have_no_translation_language():
    lyrics = parse_ttml('<tt xmlns="http://www.w3.org/ns/ttml"><body><p begin="1.0">a</p></body></tt>')
    assert lyrics.translation_lang == "" and lyrics.lines[0].translation == ""


class Response:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def json(self):
        return self.payload


def lyrics_of(*texts, translated=()):
    return Lyrics(tuple(LyricLine(text, i * 1000, translation=translated[i] if i < len(translated) else "")
                        for i, text in enumerate(texts)), synced=True, source="p")


def test_unison_fills_missing_translations_in_the_target_language():
    sent = []

    def post(url, json):
        sent.append(json)
        return Response({"lines": [{"translation": "Llamaré tu nombre", "needsTranslation": True},
                                   {"translation": "", "needsTranslation": False}]})

    result = UnisonTranslator(post).enrich(lyrics_of("君の名前を呼ぶよ", "Hello", "", "夜", translated=("", "", "", "Noche")), "es")
    assert sent == [{"lines": ["君の名前を呼ぶよ", "Hello"], "to": "es"}]
    assert [line.translation for line in result.lines] == ["Llamaré tu nombre", "", "", "Noche"]


def test_unison_failures_leave_the_lyrics_untouched():
    def post(url, json):
        raise ConnectionError("offline")

    lyrics = lyrics_of("君の名前を呼ぶよ")
    assert UnisonTranslator(post).enrich(lyrics, "es") is lyrics
    assert UnisonTranslator(lambda url, json: Response({}, 500)).enrich(lyrics, "es") is lyrics
    # a reply that does not match the lines sent is ignored
    assert UnisonTranslator(lambda url, json: Response({"lines": []})).enrich(lyrics, "es") is lyrics


class Translator:
    def __init__(self):
        self.calls = []

    def enrich(self, lyrics, target):
        self.calls.append(target)
        return Lyrics(tuple(LyricLine(line.text, line.time_ms, translation=f"[{target}] {line.text}")
                            for line in lyrics.lines), lyrics.synced, lyrics.source)


def fetch_once(service, wait_until):
    got = []
    service.fetch({"videoId": "v1", "title": "T", "artists": [{"name": "A"}]}, got.append)
    assert wait_until(lambda: got)
    return got[0]


def provider_with(lyrics):
    class Provider:
        name = "p"

        def fetch(self, query):
            return lyrics
    return Provider()


def test_translation_off_removes_provider_translations(qapp, wait_until):
    runner = TaskRunner("tr-off", 1)
    apple = Lyrics((LyricLine("夜", 0, translation="Night"),), synced=True, source="p", translation_lang="en")
    translator = Translator()
    try:
        service = LyricsService([provider_with(apple)], runner, translator=translator, translate=False,
                                translation_target=lambda: "en")
        assert fetch_once(service, wait_until).lines[0].translation == "" and translator.calls == []
    finally:
        runner.shutdown()


def test_apple_translation_in_the_app_language_is_kept(qapp, wait_until):
    runner = TaskRunner("tr-apple", 1)
    apple = Lyrics((LyricLine("夜", 0, translation="Night"),), synced=True, source="p", translation_lang="en")
    translator = Translator()
    try:
        service = LyricsService([provider_with(apple)], runner, translator=translator, translate=True,
                                translation_target=lambda: "en")
        assert fetch_once(service, wait_until).lines[0].translation == "Night" and translator.calls == []
    finally:
        runner.shutdown()


def test_other_language_translations_are_replaced_by_the_translator(qapp, wait_until):
    runner = TaskRunner("tr-other", 1)
    apple = Lyrics((LyricLine("夜", 0, translation="Night"),), synced=True, source="p", translation_lang="en")
    translator = Translator()
    try:
        service = LyricsService([provider_with(apple)], runner, translator=translator, translate=True,
                                translation_target=lambda: "es")
        assert fetch_once(service, wait_until).lines[0].translation == "[es] 夜" and translator.calls == ["es"]
    finally:
        runner.shutdown()


def test_toggling_translation_refreshes_the_lyrics_once(qapp):
    runner = TaskRunner("tr-toggle", 1)
    try:
        service = LyricsService([], runner, translator=Translator(), translate=False, translation_target=lambda: "es")
        resets = []
        service.reset.connect(lambda: resets.append(1))
        service.set_translate(True)
        service.set_translate(True)
        assert resets == [1]
    finally:
        runner.shutdown()


@pytest.fixture
def rig(qapp):
    r = Rig()
    yield r
    r.dispose()


# part 2: setting, settings dialog, lyrics panel and the "Translate" button

def test_translation_setting_is_off_by_default_and_tolerant(rig):
    from domain.settings import Settings
    from ui.settings_dialog import SettingsDialog

    assert Settings().translated_lyrics is False
    assert Settings.from_dict({"translated_lyrics": "si"}).translated_lyrics is False
    assert Settings.from_dict({"translated_lyrics": True}).translated_lyrics is True
    changes = []
    dialog = SettingsDialog(rig.window, Settings(), True, lambda **kw: changes.append(kw))
    dialog.translated_lyrics.setChecked(True)
    assert changes[-1] == {"translated_lyrics": True}
    dialog.deleteLater()


def test_side_panel_shows_the_translation_under_plain_and_word_synced_lines(qapp):
    from domain.models import LyricWord
    from ui.components.side_panel import SidePanel

    panel = SidePanel()
    panel.set_lyrics(Lyrics((LyricLine("夜", 0, romanization="yoru", translation="Noche"),
                             LyricLine("sin", 1000)), synced=True))
    label = panel._lyrics.itemWidget(panel._lyrics.item(0))
    assert "yoru" in label.text() and "Noche" in label.text()
    panel.highlight_lyric(0)
    assert "Noche" in label.text()
    assert panel._lyrics.itemWidget(panel._lyrics.item(1)) is None

    word = LyricLine("hi", 0, 1000, (LyricWord("hi", 0, 1000),), translation="hola")
    panel.set_lyrics(Lyrics((word,), synced=True, source="s"))
    panel.set_lyric_progress(0, 0)
    assert "hola" in panel._lyric_words[0][0].text()


def test_translate_button_and_setting_stay_in_sync(rig, tmp_path):
    from infra.settings_repository import SettingsRepository
    from presenters.player_presenter import PlayerPresenter
    from services.settings_service import SettingsService

    settings = SettingsService(SettingsRepository(str(tmp_path / "s.json")))
    side = rig.window.side_panel
    rig.keep(PlayerPresenter(rig.window, rig.playback, settings=settings))
    assert not side._translate_button.isChecked()
    side._translate_button.click()
    assert settings.settings.translated_lyrics is True
    settings.update(translated_lyrics=False)
    assert not side._translate_button.isChecked()
