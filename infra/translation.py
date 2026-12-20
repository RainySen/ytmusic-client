from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any, Callable

import requests

from domain.models import Lyrics

log = logging.getLogger(__name__)

URL = "https://unison.boidu.dev/translate"
USER_AGENT = "SeinyFM/1.0 (https://github.com/RainySen/ytmusic-client)"
TIMEOUT_S = 8
MAX_LINES = 200
MAX_LINE_CHARS = 500
ATTRIBUTION = "Unison"

HttpPost = Callable[..., Any]


def _http_post(url: str, json: dict):
    return requests.post(url, json=json, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT_S)


# online: sends the lyric lines to Unison, so it only runs when the user turns translation on
class UnisonTranslator:
    def __init__(self, http_post: HttpPost = _http_post):
        self._post = http_post

    def enrich(self, lyrics: Lyrics, target: str) -> Lyrics:
        pending = [(i, line) for i, line in enumerate(lyrics.lines) if line.text.strip() and not line.translation]
        if not pending or len(lyrics.lines) > MAX_LINES:
            return lyrics
        try:
            response = self._post(URL, json={"lines": [line.text[:MAX_LINE_CHARS] for _i, line in pending],
                                             "to": target})
            response.raise_for_status()
            results = (response.json() or {}).get("lines") or []
        except Exception as exc:
            log.info("Lyrics translation unavailable: %s", exc)
            return lyrics
        if len(results) != len(pending):
            return lyrics
        lines = list(lyrics.lines)
        for (index, line), result in zip(pending, results):
            result = result if isinstance(result, dict) else {}
            translation = result.get("translation") or ""
            # lines already in the target language come back with needsTranslation false
            if translation and result.get("needsTranslation", True):
                lines[index] = replace(line, translation=translation)
        return replace(lyrics, lines=tuple(lines))
