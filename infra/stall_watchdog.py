from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections.abc import Mapping

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtGui import QGuiApplication

log = logging.getLogger(__name__)

ENV = "SEINY_STALL_MS"
HEARTBEAT_MS = 20
WATCH_EVERY_S = 0.01
APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def threshold_from(environ: Mapping[str, str]) -> int:
    try:
        return max(0, int(environ.get(ENV, "0")))
    except ValueError:
        return 0


def _is_app_file(path: str) -> bool:
    return (path.startswith(APP_ROOT) and path != os.path.abspath(__file__)
            and not any(part in path for part in (".venv", "site-packages")))


# innermost app frames first: qt, stdlib and libraries say nothing about what to fix
def app_frames(frame, limit: int = 3) -> tuple[str, ...]:
    found = []
    while frame is not None and len(found) < limit:
        path = os.path.abspath(frame.f_code.co_filename)
        if _is_app_file(path):
            found.append(f"{os.path.relpath(path, APP_ROOT)}:{frame.f_lineno} {frame.f_code.co_name}")
        frame = frame.f_back
    return tuple(found)


# dev tool: the ui thread beats every 20 ms, a side thread grabs the ui stack when beats stop
class StallWatchdog(QObject):
    def __init__(self, threshold_ms: int, clock=time.monotonic, parent: QObject | None = None):
        super().__init__(parent)
        self._threshold_s = threshold_ms / 1000
        self._clock = clock
        self._ui_thread = threading.get_ident()
        self._lock = threading.Lock()
        self._beat = clock()
        self._where: tuple[str, ...] | None = None
        self._stats: dict[tuple[str, ...], list[float]] = {}
        self._stop = threading.Event()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.setInterval(HEARTBEAT_MS)
        self._timer.timeout.connect(self.beat)
        self._thread = threading.Thread(target=self._watch, name="stall-watchdog", daemon=True)

    def start(self) -> None:
        self._beat = self._clock()
        self._timer.start()
        self._thread.start()
        log.info("Stall watchdog on: UI stalls over %d ms are logged", round(self._threshold_s * 1000))

    def stop(self) -> None:
        self._timer.stop()
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1)
        for line in self.summary():
            log.info(line)

    def beat(self) -> None:
        now = self._clock()
        with self._lock:
            late_s = now - self._beat - HEARTBEAT_MS / 1000
            where = self._where
            self._beat, self._where = now, None
        if late_s >= self._threshold_s:
            where = where or ("(not caught: native code held the ui thread)",)
            # hidden window: nobody sees the hitch, keep it apart from the ones that matter
            if QGuiApplication.applicationState() != Qt.ApplicationActive:
                where = ("[background]",) + where
            self._record(late_s * 1000, where)

    def check(self) -> None:
        with self._lock:
            stalled = self._where is None and self._clock() - self._beat >= self._threshold_s
        if not stalled:
            return
        frame = sys._current_frames().get(self._ui_thread)
        where = app_frames(frame) or ("(outside app code)",)
        with self._lock:
            if self._where is None:
                self._where = where

    def summary(self) -> list[str]:
        if not self._stats:
            return ["Stall summary: no UI stalls"]
        rows = sorted(self._stats.items(), key=lambda item: item[1][1], reverse=True)
        return ["Stall summary (count, total ms, worst ms, where):"] + [
            f"  {int(count):4d} {total:8.0f} {worst:6.0f}  {' <- '.join(where)}" for where, (count, total, worst) in rows]

    def _record(self, stall_ms: float, where: tuple[str, ...]) -> None:
        count, total, worst = self._stats.get(where, (0, 0.0, 0.0))
        self._stats[where] = [count + 1, total + stall_ms, max(worst, stall_ms)]
        log.info("UI stall %.0f ms at %s", stall_ms, " <- ".join(where))

    def _watch(self) -> None:
        while not self._stop.wait(WATCH_EVERY_S):
            self.check()


def start_from_env(environ: Mapping[str, str] = os.environ) -> StallWatchdog | None:
    threshold = threshold_from(environ)
    if not threshold:
        return None
    watchdog = StallWatchdog(threshold)
    watchdog.start()
    return watchdog
