"""Searching and recommendations for YouTube and YouTube Music.

* ``py-yt-search`` (``py_yt``) searches ordinary YouTube.
* ``ytmusicapi`` searches YouTube Music and gives the "up next" list used for autoplay.
* Neither finds the media link: that is ``yt_dlp_client.YtDlpClient``.

Every function returns plain dictionaries in one shape (``id``, ``videoId``, ``title``,
``uploader``, ``duration`` in seconds, ``is_live``, ``webpage_url``; music results also carry
``artists``), and raises ``errors.ServiceError`` with a readable message on failure.
An empty result is an empty list, never an error.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional

from bot import errors

logger = logging.getLogger(__name__)

SEARCH_TIMEOUT_SECONDS = 15.0
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_WATCHING_RE = re.compile(r"\bwatching\b", re.IGNORECASE)
_LIVE_QUERY_RE = re.compile(
    r"(?:^|[^\w])(?:live|livestream|live\s+stream|siaran\s+langsung|langsung|24\s*/\s*7)(?:$|[^\w])",
    re.IGNORECASE,
)

# py-yt-search keeps ONE shared aiohttp session, bound to the event loop that created it (see
# py_yt.core.session.get_session). Every ordinary YouTube search therefore runs on the one loop of
# _SearchWorker, so that session is created once and reused, and is closed at shutdown.
_music_client = None
_music_lock = threading.Lock()


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def parse_duration(text: Any) -> int:
    """``"3:21"`` or ``"1:02:03"`` as seconds; 0 when it is not a time (a broadcast has none)."""
    if isinstance(text, (int, float)):
        return max(int(text), 0)
    if not isinstance(text, str) or not text.strip():
        return 0
    seconds = 0
    for part in text.strip().split(":"):
        if not part.isdigit():
            return 0
        seconds = seconds * 60 + int(part)
    return seconds


def wants_live(query: str) -> bool:
    return bool(_LIVE_QUERY_RE.search(query or ""))


def prefer_live_entries(entries: List[Dict[str, Any]], query: str) -> List[Dict[str, Any]]:
    """When the query asks for a broadcast, those that are on air come first (order kept)."""
    if not wants_live(query) or not any(entry.get("is_live") for entry in entries):
        return entries
    return [e for e in entries if e.get("is_live")] + [e for e in entries if not e.get("is_live")]


class _SearchWorker:
    """One background thread that owns one asyncio event loop for the py-yt-search requests.

    * The loop is created lazily by the first search, on its own thread; nothing else touches it
      except through ``asyncio.run_coroutine_threadsafe`` and ``call_soon_threadsafe``.
    * The aiohttp session of py_yt is created by the first request on that loop and kept for the
      following ones (searches may run side by side: they share the session of the one loop).
    * ``shutdown()`` cancels what still runs, closes the session on the loop, stops the loop and
      joins the thread. A search after that raises ServiceError.
    """

    def __init__(self, name: str = "YtSearchWorker") -> None:
        self._name = name
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self.session_used = False
        self.loops_created = 0

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def loop(self) -> Optional[asyncio.AbstractEventLoop]:
        return self._loop

    @property
    def thread(self) -> Optional[threading.Thread]:
        return self._thread

    def _ensure_started(self) -> "tuple[asyncio.AbstractEventLoop, float]":
        """The running loop, and how long starting the worker took (0 when it already ran)."""
        with self._lock:
            if self._closed:
                raise errors.ServiceError("YouTube search is shut down")
            if self._thread is not None and self._thread.is_alive() and self._loop is not None:
                return self._loop, 0.0
            started_at = time.perf_counter()
            ready = threading.Event()
            holder: Dict[str, asyncio.AbstractEventLoop] = {}

            def target() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                holder["loop"] = loop
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    try:
                        loop.run_until_complete(loop.shutdown_asyncgens())
                    finally:
                        loop.close()

            thread = threading.Thread(target=target, name=self._name, daemon=True)
            thread.start()
            if not ready.wait(5.0):
                raise errors.ServiceError("The YouTube search worker did not start")
            self._loop, self._thread = holder["loop"], thread
            self.loops_created += 1
            return self._loop, (time.perf_counter() - started_at) * 1000

    def run(self, coroutine_factory, timeout: float):
        """Run ``coroutine_factory()`` on the worker loop and wait for it.

        Returns ``(value, startup_ms, enqueue_ms)``: how long the worker took to start (0 when it
        already ran) and how long the coroutine waited on the loop before it began.
        """
        loop, startup_ms = self._ensure_started()
        submitted_at = time.perf_counter()

        async def wrapper():
            enqueue_ms = (time.perf_counter() - submitted_at) * 1000
            self.session_used = True
            return await coroutine_factory(), enqueue_ms

        try:
            future = asyncio.run_coroutine_threadsafe(wrapper(), loop)
        except RuntimeError as error:  # the loop was closed by a shutdown that raced with us
            raise errors.ServiceError("YouTube search is shut down") from error
        try:
            value, enqueue_ms = future.result(timeout=timeout)
        except concurrent.futures.TimeoutError as error:
            future.cancel()
            raise TimeoutError(f"no answer within {timeout:.0f} s") from error
        except concurrent.futures.CancelledError as error:
            raise errors.ServiceError("YouTube search was cancelled by a shutdown") from error
        return value, startup_ms, enqueue_ms

    def shutdown(self, timeout: float = 5.0) -> None:
        """Stop the worker cleanly; safe to call twice, from any thread (also from the loop's own)."""
        with self._lock:
            self._closed = True
            loop, thread = self._loop, self._thread
            self._loop = self._thread = None
        if loop is None or thread is None:
            return
        if thread is threading.current_thread():
            loop.call_soon_threadsafe(loop.stop)
            return
        if loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(self._drain(self.session_used), loop).result(timeout)
            except Exception:
                logger.debug("The search worker did not drain cleanly", exc_info=True)
            loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout)

    @staticmethod
    async def _drain(close_the_session: bool) -> None:
        pending = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if close_the_session:
            try:
                from py_yt import close_session

                await close_session()
            except Exception:  # closing must never get in the way of the shutdown
                logger.debug("Could not close the search session", exc_info=True)


_worker = _SearchWorker()


def shutdown() -> None:
    """Close the search session and stop the search worker (called from Bot.close)."""
    _worker.shutdown()


# ------------------------------------------------------------------------- YouTube

def entry_from_video(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One py-yt-search video component as a result entry; None for anything else."""
    if not isinstance(item, dict) or item.get("type") not in (None, "video"):
        return None
    video_id = item.get("id") or ""
    if not _VIDEO_ID_RE.match(video_id):
        return None
    views = item.get("viewCount") or {}
    view_text = " ".join(str(views.get(key) or "") for key in ("text", "short"))
    duration = parse_duration(item.get("duration"))
    is_live = not duration and bool(_WATCHING_RE.search(view_text))
    channel = item.get("channel") or {}
    return {
        "id": video_id,
        "videoId": video_id,
        "title": item.get("title") or "",
        "uploader": channel.get("name") or "",
        "duration": duration,
        "is_live": is_live,
        "webpage_url": watch_url(video_id),
    }


def search_videos(query: str, limit: int) -> List[Dict[str, Any]]:
    """Search ordinary YouTube with py-yt-search."""
    query = (query or "").strip()
    if not query:
        return []
    limit = max(int(limit or 1), 1)

    async def search() -> "tuple[Any, float]":
        from py_yt import VideosSearch

        started = time.perf_counter()
        data = await VideosSearch(query, limit=max(limit, 20), timeout=SEARCH_TIMEOUT_SECONDS).next()
        return data, (time.perf_counter() - started) * 1000

    started_at = time.perf_counter()
    try:
        (data, request_ms), startup_ms, enqueue_ms = _worker.run(search, SEARCH_TIMEOUT_SECONDS + 5.0)
    except errors.ServiceError:
        raise
    except Exception as error:
        raise errors.ServiceError(f"YouTube search failed: {error}") from error
    parse_started = time.perf_counter()
    results = (data or {}).get("result") if isinstance(data, dict) else None
    entries = [entry for entry in (entry_from_video(item) for item in (results or [])) if entry]
    entries = prefer_live_entries(entries, query)[:limit]
    now = time.perf_counter()
    logger.info(
        "[SearchTiming] youtube_search worker_start_ms=%.1f enqueue_ms=%.2f request_ms=%.1f "
        "parse_ms=%.2f total_ms=%.1f results=%d",
        startup_ms, enqueue_ms, request_ms, (now - parse_started) * 1000, (now - started_at) * 1000,
        len(entries),
    )
    return entries


# ------------------------------------------------------------------- YouTube Music

def _music():
    """The shared, unauthenticated ytmusicapi client (created on first use)."""
    global _music_client
    with _music_lock:
        if _music_client is None:
            from ytmusicapi import YTMusic

            _music_client = YTMusic()
        return _music_client


def entry_from_music(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One ytmusicapi song / video / watch-playlist item as a result entry."""
    if not isinstance(item, dict):
        return None
    video_id = item.get("videoId") or ""
    if not _VIDEO_ID_RE.match(video_id):
        return None
    artists = [
        {"name": artist["name"]}
        for artist in (item.get("artists") or item.get("artist") or [])
        if isinstance(artist, dict) and artist.get("name")
    ]
    uploader = ", ".join(artist["name"] for artist in artists) or str(item.get("author") or "")
    duration = item.get("duration_seconds")
    if not isinstance(duration, (int, float)):
        duration = parse_duration(item.get("duration") or item.get("length"))
    return {
        "id": video_id,
        "videoId": video_id,
        "title": item.get("title") or "",
        "uploader": uploader,
        "artists": artists,
        "album": (item.get("album") or {}).get("name", "") if isinstance(item.get("album"), dict) else "",
        "duration": int(duration or 0),
        "is_live": False,
        "webpage_url": watch_url(video_id),
    }


def search_music(query: str, limit: int) -> List[Dict[str, Any]]:
    """Search YouTube Music (songs first, then videos when there are no songs)."""
    query = (query or "").strip()
    if not query:
        return []
    limit = max(int(limit or 1), 1)
    try:
        client = _music()
        raw = client.search(query, filter="songs", limit=max(limit, 5))
        if not raw:
            raw = client.search(query, filter="videos", limit=max(limit, 5))
    except Exception as error:
        raise errors.ServiceError(f"YouTube Music search failed: {error}") from error
    entries = [entry for entry in (entry_from_music(item) for item in raw or []) if entry]
    return entries[:limit]


def music_recommendations(video_id: str, limit: int = 20) -> List[Dict[str, Any]]:
    """The "up next" radio of a video (used for autoplay). Empty when there is none."""
    if not _VIDEO_ID_RE.match(video_id or ""):
        return []
    limit = min(max(int(limit or 20), 1), 50)
    try:
        client = _music()
        try:
            playlist = client.get_watch_playlist(videoId=video_id, radio=True, limit=limit + 1)
        except Exception as error:
            logger.debug("Radio watch playlist failed for %s (%s); trying the plain one", video_id, error)
            playlist = client.get_watch_playlist(videoId=video_id, limit=limit + 1)
    except Exception as error:
        raise errors.ServiceError(f"YouTube Music recommendations failed: {error}") from error
    tracks = (playlist or {}).get("tracks") or []
    entries = [entry for entry in (entry_from_music(item) for item in tracks) if entry]
    return [entry for entry in entries if entry["videoId"] != video_id][:limit]
