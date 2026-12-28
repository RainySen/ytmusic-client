from __future__ import annotations

import logging
from typing import Callable, Protocol

from PySide6.QtCore import QObject, Signal

from core.config import (
    EXTEND_BATCH, EXTEND_BATCH_UNLIMITED, MAX_CONSECUTIVE_PLAY_FAILURES, PREFETCH_AHEAD, QUEUE_HISTORY_LIMIT, STREAM_RETRIES,
    RADIO_EXHAUSTED_RATIO, RADIO_FETCH, RADIO_STAGE_START,
)
from core.i18n import t
from domain.models import Track
from domain.volume import gain
from domain.play_queue import LOOP_QUEUE, LOOP_SONG, PlayQueue
from domain.stream_cache import StreamInfo
from services.catalog_service import CatalogService
from services.notifier import Notifier
from services.stream_service import StreamService

log = logging.getLogger(__name__)

PREVIOUS_RESTART_MS = 3000


class AudioBackend(Protocol):
    position_changed: Signal
    time_changed: Signal
    time_ms_changed: Signal
    finished: Signal
    failed: Signal

    @property
    def is_playing(self) -> bool: ...
    @property
    def has_media(self) -> bool: ...
    def play_url(self, url: str) -> None: ...
    def pause(self) -> None: ...
    def resume(self) -> None: ...
    def stop(self) -> None: ...
    def seek(self, fraction: float) -> None: ...
    def seek_by(self, delta_ms: int) -> None: ...
    def set_poll_interval(self, ms: int) -> None: ...
    def set_volume(self, volume: int) -> None: ...


class PlaybackService(QObject):
    track_loading = Signal(dict)
    track_started = Signal(dict)
    playing_changed = Signal(bool)
    stopped = Signal()

    progress = Signal(float)
    time_changed = Signal(int, int)
    time_ms = Signal(int)

    def __init__(self, queue: PlayQueue, streams: StreamService, audio: AudioBackend,
                 catalog: CatalogService, notifier: Notifier, parent: QObject | None = None,
                 radio_size: Callable[[], int] | None = None, auto_queue: Callable[[], bool] | None = None,
                 previous_restarts: Callable[[], bool] | None = None):
        super().__init__(parent)
        self._radio_size = radio_size
        self._auto_queue = auto_queue
        self._previous_restarts = previous_restarts
        self._elapsed_ms = 0
        self._queue = queue
        self._streams = streams
        self._audio = audio
        self._catalog = catalog
        self._notifier = notifier

        self._pending: Track | None = None
        self._current_video: str | None = None
        self._retry_video: str | None = None
        self._retries = 0
        self._failures = 0
        self._extending = False
        self._radio_pending = False
        self._wait_for_extension = False
        self._radio_served: set[str] = set()
        self._extend_seed: str | None = None

        audio.position_changed.connect(self.progress)
        audio.time_changed.connect(self.time_changed)
        audio.time_ms_changed.connect(self.time_ms)
        audio.time_ms_changed.connect(self._track_elapsed)
        audio.finished.connect(self._on_audio_finished)
        audio.failed.connect(self._on_audio_failed)
        streams.resolved.connect(self._on_stream_resolved)
        streams.failed.connect(self._on_stream_failed)

    @property
    def queue(self) -> PlayQueue:
        return self._queue

    @property
    def is_loading(self) -> bool:
        return self._pending is not None

    @property
    def is_playing(self) -> bool:
        return self._audio.is_playing

    def play_track(self, song: Track | None) -> None:
        video_id = song.get("videoId") if song else None
        if not song or not video_id:
            self._notifier.error(t("player.error.unavailable"))
            return
        if video_id != self._retry_video:
            self._retry_video = None
            self._retries = 0
        self._audio.stop()
        self._elapsed_ms = 0
        self._current_video = None
        self._pending = song
        self._wait_for_extension = False
        self.track_loading.emit(song)
        self._streams.request(video_id)

    def play_collection(self, songs: list[Track], start: int = 0) -> None:
        songs = [s for s in songs if s.get("videoId")]
        if not songs:
            return
        self._queue.replace(songs, start)
        self.play_track(self._queue.current)

    def play_queue_index(self, index: int) -> None:
        song = self._queue.jump_to(index)
        if song:
            self.play_track(song)

    def start_radio(self, seed: Track) -> None:
        video_id = seed.get("videoId")
        if not video_id:
            return
        size = self._radio_size() if self._radio_size else None
        if self._radio_size:
            self._queue.radio_limit = size or None
        if not self._auto_enabled():
            self.play_track(self._queue.start_radio(seed))
            return
        self._radio_pending = True
        self._radio_served = {video_id}
        self.play_track(self._queue.start_radio(seed))
        self._request_radio(video_id, min(size, RADIO_FETCH) if size else RADIO_FETCH)

    def _auto_enabled(self) -> bool:
        return self._auto_queue is None or self._auto_queue()

    def _request_radio(self, video_id: str, limit: int) -> None:
        self._catalog.recommendations(
            video_id, limit,
            lambda recs: self._on_radio_ready(video_id, recs, limit),
            self._on_radio_failed,
            key="radio",
        )

    def _next_radio_limit(self, limit_used: int, loaded: int) -> int | None:
        if not self._radio_size:
            return None
        size = self._radio_size()
        target = size if size else RADIO_STAGE_START
        if len(self._queue) >= target or limit_used >= target or loaded < limit_used * RADIO_EXHAUSTED_RATIO:
            return None
        following = RADIO_STAGE_START if limit_used <= RADIO_FETCH else limit_used * 2
        return min(following, target)

    def _on_radio_failed(self, exc: Exception) -> None:
        self._radio_pending = False
        log.warning("Radio recommendations failed: %s", exc)
        self._maybe_extend()

    def _on_radio_ready(self, seed_video_id: str, recommendations: list[Track], limit: int = RADIO_FETCH) -> None:
        self._radio_pending = False
        if self._queue.radio_seed != seed_video_id or not self._auto_enabled():
            return
        added = self._queue.add_radio_tail(seed_video_id, recommendations)
        self._radio_served |= self._queue.video_ids()
        self._prefetch_upcoming()
        following = self._next_radio_limit(limit, len(recommendations)) if added else None
        if following:
            self._request_radio(seed_video_id, following)

    def toggle_pause(self) -> None:
        if self._pending is not None:
            return
        if self._audio.has_media:
            if self._audio.is_playing:
                self._audio.pause()
                self.playing_changed.emit(False)
            else:
                self._audio.resume()
                self.playing_changed.emit(True)
            return
        self.play_track(self._queue.current)

    def next(self) -> None:
        self._maybe_extend()
        song = self._queue.next()
        if song:
            self.play_track(song)
        else:
            self._wait_for_extension = self._extending

    def _track_elapsed(self, ms: int) -> None:
        self._elapsed_ms = ms

    def previous(self) -> None:
        restarts = self._previous_restarts is not None and self._previous_restarts()
        if restarts and self._audio.has_media and self._elapsed_ms > PREVIOUS_RESTART_MS:
            self._audio.seek(0.0)
            return
        song = self._queue.previous()
        if song:
            self.play_track(song)

    def seek(self, fraction: float) -> None:
        self._audio.seek(fraction)

    def rewind(self, seconds: int) -> None:
        self.seek_by(-seconds * 1000)

    def seek_by(self, delta_ms: int) -> None:
        self._audio.seek_by(delta_ms)

    def set_progress_interval(self, ms: int) -> None:
        self._audio.set_poll_interval(ms)

    def set_volume(self, volume: int) -> None:
        self._audio.set_volume(gain(volume))

    def enqueue_next(self, song: Track) -> None:
        if not song.get("videoId"):
            return
        if self._queue.insert_next(song):
            self.play_track(song)
        else:
            self._streams.prefetch([song["videoId"]])

    def enqueue_last(self, song: Track) -> None:
        if not song.get("videoId"):
            return
        if self._queue.append(song):
            self.play_track(song)
        else:
            self._streams.prefetch([song["videoId"]])

    def enqueue_next_many(self, songs: list[Track]) -> None:
        songs = [s for s in songs if s.get("videoId")]
        if not songs:
            return
        if self._queue.insert_next_many(songs):
            self.play_track(self._queue.current)
        else:
            self._streams.prefetch([songs[0]["videoId"]])

    def enqueue_last_many(self, songs: list[Track]) -> None:
        songs = [s for s in songs if s.get("videoId")]
        if not songs:
            return
        if self._queue.append_many(songs):
            self.play_track(self._queue.current)
        else:
            self._prefetch_upcoming()

    def shuffle(self) -> None:
        self._queue.shuffle_upcoming()
        self._prefetch_upcoming()

    def preload(self, song: Track) -> None:
        if song.get("videoId"):
            self._streams.prefetch([song["videoId"]])

    def remove_from_queue(self, index: int) -> None:
        self._queue.remove_at(index)

    def move_in_queue(self, source: int, destination: int) -> None:
        self._queue.move(source, destination)

    def clear_queue(self) -> None:
        self._queue.clear_except_current()

    def toggle_loop(self) -> int:
        return self._queue.toggle_loop()

    def _on_stream_resolved(self, video_id: str, info: StreamInfo) -> None:
        song = self._pending
        if song is None or song.get("videoId") != video_id:
            return
        self._pending = None
        self._failures = 0
        try:
            self._audio.play_url(info.url)
        except Exception:
            log.exception("Audio backend failed to start playback")
            self.playing_changed.emit(False)
            self._notifier.error(t("player.error.audio_start"))
            return
        self._current_video = video_id
        self.track_started.emit(song)
        self.playing_changed.emit(True)
        self._prefetch_upcoming()
        self._maybe_extend()

    def _on_stream_failed(self, video_id: str, message: str) -> None:
        song = self._pending
        if song is None or song.get("videoId") != video_id:
            return
        self._pending = None
        self.playing_changed.emit(False)
        self._notifier.error(t("player.error.play_failed", title=song.get('title', video_id), message=message))
        self._skip_after_failure()

    def _on_audio_failed(self) -> None:
        video_id, self._current_video = self._current_video, None
        song = self._queue.current
        if video_id is None or not song or song.get("videoId") != video_id:
            return
        # googlevideo returns a sporadic 403; a fresh url usually works
        if self._retries < STREAM_RETRIES:
            self._retries += 1
            log.warning("Audio failed for %s, retrying with a fresh url (%d/%d)", video_id, self._retries, STREAM_RETRIES)
            self._retry_video = video_id
            self._streams.invalidate(video_id)
            self.play_track(song)
            return
        self._retry_video = None
        self._retries = 0
        self.playing_changed.emit(False)
        self._notifier.error(t("player.error.audio", title=song.get('title', video_id)))
        self._skip_after_failure()

    def _on_audio_finished(self) -> None:
        self._current_video = None
        self._retry_video = None
        if self._queue.loop_mode == LOOP_SONG and self._queue.current:
            self.play_track(self._queue.current)
            return
        self._maybe_extend()
        song = self._queue.next()
        if song:
            self.play_track(song)
            return
        self.playing_changed.emit(False)
        self._wait_for_extension = self._extending
        self.stopped.emit()

    def _skip_after_failure(self) -> None:
        self._failures += 1
        if self._failures >= MAX_CONSECUTIVE_PLAY_FAILURES:
            self._notifier.warning(t("player.error.stopped"))
            self._failures = 0
            return
        song = self._queue.next()
        if song:
            self.play_track(song)

    def _prefetch_upcoming(self) -> None:
        ids = [s["videoId"] for s in self._queue.upcoming(PREFETCH_AHEAD) if s.get("videoId")]
        self._streams.prefetch(ids)

    def _maybe_extend(self) -> None:
        queue = self._queue
        if (not self._auto_enabled() or self._extending or self._radio_pending or queue.loop_mode == LOOP_QUEUE
                or queue.remaining_after_current() > 1):
            return
        seed = queue.anchor
        if not seed:
            return
        self._request_extension(seed)

    def _request_extension(self, seed: str) -> None:
        self._extending = True
        self._extend_seed = seed
        # same radio, deeper page: skip what it already served (played songs get trimmed from the queue)
        depth = len(self._radio_served) if seed == self._queue.radio_seed else 0
        self._catalog.recommendations(
            seed, depth + self._extend_batch() + 4,
            self._on_extension_ready, self._on_extension_failed, key="extend",
        )

    def _extend_batch(self) -> int:
        return EXTEND_BATCH_UNLIMITED if self._radio_size and not self._radio_size() else EXTEND_BATCH

    # autoplay switch: off drops suggestions, on refills from the last song
    def set_auto_queue(self, enabled: bool) -> None:
        if not enabled:
            self._radio_pending = False
            self._wait_for_extension = False
            self._queue.drop_auto_upcoming()
            return
        seed = self._queue.anchor
        if not seed or self._extending:
            return
        size = self._radio_size() if self._radio_size else 0
        batch = size or RADIO_FETCH
        self._extending = True
        self._catalog.recommendations(seed, batch + 4, lambda recs: self._on_refill_ready(recs, batch),
                                      self._on_extension_failed, key="extend")

    def _on_refill_ready(self, recommendations: list[Track], batch: int) -> None:
        self._extending = False
        if not self._auto_enabled():
            return
        queued = self._queue.video_ids()
        fresh = [r for r in recommendations if r.get("videoId") not in queued][:batch]
        self._queue.extend_unique(fresh, auto=True)
        self._prefetch_upcoming()

    def _on_extension_ready(self, recommendations: list[Track]) -> None:
        self._extending = False
        if not self._auto_enabled():
            self._wait_for_extension = False
            return
        on_radio = self._extend_seed is not None and self._extend_seed == self._queue.radio_seed
        skip = self._queue.video_ids() | (self._radio_served if on_radio else set())
        fresh = [r for r in recommendations if r.get("videoId") not in skip][:self._extend_batch()]
        last = self._queue.last.get("videoId") if self._queue.last else None
        if not fresh and last and self._extend_seed != last:
            # anchor exhausted: continue from the last song rather than stopping
            self._request_extension(last)
            return
        if on_radio:
            self._radio_served |= {r.get("videoId") for r in fresh}
        self._queue.extend_unique(fresh, auto=True)
        self._queue.trim_played(QUEUE_HISTORY_LIMIT)
        self._prefetch_upcoming()
        if self._wait_for_extension:
            self._wait_for_extension = False
            song = self._queue.next()
            if song:
                self.play_track(song)

    def _on_extension_failed(self, exc: Exception) -> None:
        self._extending = False
        self._wait_for_extension = False
        log.warning("Could not extend the queue: %s", exc)
