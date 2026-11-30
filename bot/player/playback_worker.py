"""Playback requests that are resolved off the command thread.

A ``p QUERY`` command used to hold its thread while yt-dlp worked out the media link. Now the
command registers a request here and returns at once; a worker resolves the link, and only when
the link is ready (and the request is still the newest one) the player switches to the new track.
Until then the song that plays now keeps playing, and nothing in the player is touched.

The phases are logged under the names playback_request_accepted, playback_worker_started,
playback_resolve_started, playback_resolve_completed, playback_commit, playback_stale_discarded
and playback_failed, all with the ``[PlaybackTiming]`` prefix.

A yt-dlp extraction cannot be interrupted, so an extraction that is already running is left to
finish and its result is thrown away when a newer request exists.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

if TYPE_CHECKING:
    from bot.player import Player
    from bot.player.track import Track

# Resolves that may run side by side. A slow one must not hold up the next request, and the
# number is bounded: requests beyond it wait in the queue, and those already replaced by a newer
# one are dropped when they reach the front.
MAX_PLAYBACK_WORKERS = 3


class PlaybackRequest:
    def __init__(
        self,
        request_id: int,
        tracks: List["Track"],
        user: Any = None,
        context: Optional[Dict[str, Any]] = None,
        label: str = "",
        on_committed: Optional[Callable[["PlaybackRequest"], None]] = None,
        on_failed: Optional[Callable[["PlaybackRequest", BaseException], None]] = None,
    ) -> None:
        self.id = request_id
        self.tracks = tracks
        self.user = user
        self.context = context or {}
        self.label = label
        self.on_committed = on_committed
        self.on_failed = on_failed
        self.accepted_at = time.perf_counter()

    def describe(self) -> str:
        name = getattr(self.user, "username", None)
        return f"request={self.id} user={name!r} query={self.label!r}"


def log_phase(phase: str, request: PlaybackRequest, **fields: Any) -> None:
    elapsed_ms = (time.perf_counter() - request.accepted_at) * 1000
    extra = "".join(f" {key}={value!r}" if isinstance(value, str) else f" {key}={value}" for key, value in fields.items())
    logging.info(f"[PlaybackTiming] {phase} {request.describe()} elapsed_ms={elapsed_ms:.2f}{extra}")


class PlaybackRequestWorker:
    def __init__(self, player: "Player", max_workers: int = MAX_PLAYBACK_WORKERS) -> None:
        self._player = player
        self._max_workers = max_workers
        self._queue: "queue.Queue[Optional[PlaybackRequest]]" = queue.Queue()
        self._lock = threading.Lock()
        self._threads: List[threading.Thread] = []
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def submit(
        self,
        tracks: List["Track"],
        user: Any = None,
        context: Optional[Dict[str, Any]] = None,
        label: str = "",
        on_committed: Optional[Callable[[PlaybackRequest], None]] = None,
        on_failed: Optional[Callable[[PlaybackRequest, BaseException], None]] = None,
    ) -> Optional[PlaybackRequest]:
        """Accept a request; it becomes the newest one and every older request becomes stale.
        Returns None (and logs it) when the worker is closed."""
        with self._lock:
            if self._closed:
                logging.warning("[PlaybackTiming] playback_request_rejected reason='the player is closed'")
                return None
            request = PlaybackRequest(
                self._player.new_playback_request_id(), tracks, user, context, label, on_committed, on_failed
            )
            # Logged before the request is queued, so a worker can never report it started first.
            log_phase("playback_request_accepted", request, pending=self._queue.qsize() + 1)
            self._queue.put(request)
            self._ensure_threads()
        return request

    def _ensure_threads(self) -> None:
        alive = [thread for thread in self._threads if thread.is_alive()]
        # one thread per waiting request, up to the limit
        while len(alive) < self._max_workers and len(alive) < self._queue.qsize() + len(alive):
            thread = threading.Thread(
                target=self._run, name=f"PlaybackWorker-{len(alive) + 1}", daemon=True
            )
            thread.start()
            alive.append(thread)
        self._threads = alive

    def close(self, timeout: float = 2.0) -> None:
        """No new requests, no commit from now on. A resolve that is running cannot be
        interrupted; its thread is a daemon and its result is discarded."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            threads = list(self._threads)
            self._threads = []
        for _ in threads:
            self._queue.put(None)
        deadline = time.time() + timeout
        for thread in threads:
            thread.join(max(0.0, deadline - time.time()))

    def _run(self) -> None:
        while True:
            request = self._queue.get()
            if request is None:
                return
            try:
                self._process(request)
            except Exception:  # a bug here must not kill the worker thread
                logging.error("[PlaybackTiming] playback_worker_error", exc_info=True)

    def _process(self, request: PlaybackRequest) -> None:
        player = self._player
        log_phase("playback_worker_started", request, thread=threading.current_thread().name)
        if self._closed or not player.is_current_playback_request(request.id):
            log_phase("playback_stale_discarded", request, stage="before_resolve")
            return
        track = request.tracks[0] if request.tracks else None
        if track is None:
            self._fail(request, IndexError("the request has no track"))
            return
        log_phase("playback_resolve_started", request)
        resolve_started = time.perf_counter()
        try:
            _ = track.url  # a dynamic track works out (and caches) its media link here
        except Exception as error:
            self._fail(request, error)
            return
        log_phase(
            "playback_resolve_completed", request,
            resolve_ms=f"{(time.perf_counter() - resolve_started) * 1000:.2f}",
        )
        if self._closed:
            log_phase("playback_stale_discarded", request, stage="after_resolve", reason="closed")
            return
        try:
            committed = player.commit_playback_request(request.id, request.tracks, request.context)
        except Exception as error:
            self._fail(request, error)
            return
        if not committed:
            log_phase("playback_stale_discarded", request, stage="after_resolve")
            return
        log_phase("playback_commit", request, track=getattr(track, "_name", "") or "")
        if request.on_committed is not None:
            try:
                request.on_committed(request)
            except Exception:
                logging.error("[PlaybackTiming] playback_notification_error", exc_info=True)

    def _fail(self, request: PlaybackRequest, error: BaseException) -> None:
        # A request that a newer one replaced is cancelled logically: its failure concerns nobody.
        if self._closed or not self._player.is_current_playback_request(request.id):
            log_phase("playback_stale_discarded", request, stage="failed", error=repr(error))
            return
        log_phase("playback_failed", request, error=repr(error))
        if request.on_failed is not None:
            try:
                request.on_failed(request, error)
            except Exception:
                logging.error("[PlaybackTiming] playback_notification_error", exc_info=True)
