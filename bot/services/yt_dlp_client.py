"""The one place where the bot talks to yt-dlp.

Everything that needs YouTube media (``yt``, ``ytm``, downloads) goes through
:class:`YtDlpClient`, so the options (FFmpeg, cookies, JavaScript runtime, format selectors)
are configured once and the same way on Windows and Linux.

* ``yt-dlp`` finds the media URL, the metadata and downloads files.
* Deno is the JavaScript runtime yt-dlp uses to solve YouTube's player challenges. It is
  looked for in the bot folder, next to this Python and on ``PATH`` (see :func:`find_deno`).
* Searching is not done here: see ``bot/services/youtube_search.py``.

A media URL of YouTube expires, so it is never kept as permanent data: :meth:`resolve` keeps
it in a small cache until shortly before its ``expire`` time and :meth:`invalidate` throws
it away when the player needs a fresh one.
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from yt_dlp import YoutubeDL

from bot import app_vars, errors, ffmpeg_locator

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------- format selectors
# Playing audio: a direct audio file first, never an HLS playlist while a direct one exists
# (FFmpegEngine plays a file link with the least trouble). Only a broadcast has nothing but HLS,
# and then the last two alternatives apply.
PLAYBACK_FORMAT = "bestaudio[protocol!=m3u8_native][protocol!=m3u8]/bestaudio/best"
# Downloading audio / video (the file is converted to mp3 / merged into mp4 by FFmpeg).
AUDIO_DOWNLOAD_FORMAT = "bestaudio/best"
VIDEO_DOWNLOAD_FORMAT = "bestvideo+bestaudio/best"

HLS_PROTOCOLS = ("m3u8", "m3u8_native")

# How long a resolved link is reused. YouTube links carry their own expiry; these are the
# fallbacks and limits (the same as the cache of the previous implementation).
STREAM_CACHE_FALLBACK_TTL_SECONDS = 5 * 60
STREAM_CACHE_MAX_TTL_SECONDS = 60 * 60
STREAM_CACHE_LIVE_MAX_TTL_SECONDS = 10 * 60
STREAM_EXPIRY_SAFETY_SECONDS = 2 * 60
RESOLVE_CACHE_MAX_ENTRIES = 512

AUDIO_CODECS = {"mp3", "m4a", "opus", "aac", "flac", "wav", "vorbis"}
_AUDIO_EXTENSION_TO_CODEC = {".mp3": "mp3", ".m4a": "m4a", ".opus": "opus", ".aac": "aac", ".flac": "flac", ".wav": "wav", ".ogg": "vorbis"}

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PATH_EXPIRE_RE = re.compile(r"/expire/(\d{9,})(?:/|$)")
_CHANNEL_ID_RE = re.compile(r"^UC[\w-]{22}$")
_CHANNEL_PATH_RE = re.compile(r"^/(?:channel/UC[\w-]{22}|@[^/]+|c/[^/]+|user/[^/]+)(?:/(videos|shorts|streams|live|playlists|featured|community|about|releases))?/?$")
_AUTH_MARKERS = ("sign in to confirm", "cookies", "sign in", "login required")


# --------------------------------------------------------------------------- helpers

def is_hls_protocol(protocol: Optional[str]) -> bool:
    return str(protocol or "").lower() in HLS_PROTOCOLS


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def extract_video_id(value: str) -> str:
    """The 11 character video id of an id or a YouTube link, or ``""``."""
    value = (value or "").strip()
    if not value:
        return ""
    if VIDEO_ID_RE.match(value):
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if host == "youtu.be":
        first = [segment for segment in parts.path.split("/") if segment][:1]
        return first[0] if first and VIDEO_ID_RE.match(first[0]) else ""
    video = parse_qs(parts.query).get("v", [""])[0]
    if VIDEO_ID_RE.match(video):
        return video
    match = re.match(r"^/(?:shorts|live|embed|v)/([A-Za-z0-9_-]{11})(?:[/?#]|$)", parts.path)
    return match.group(1) if match else ""


def stream_cache_ttl_seconds(stream_url: str, live: bool = False, now: Optional[float] = None) -> float:
    """Seconds a resolved link may be reused. 0 when it is (nearly) expired."""
    now = time.time() if now is None else now
    ttl = STREAM_CACHE_FALLBACK_TTL_SECONDS
    try:
        parts = urlsplit(stream_url)
        raw = parse_qs(parts.query).get("expire", [""])[0]
        if not raw:
            match = _PATH_EXPIRE_RE.search(parts.path)
            raw = match.group(1) if match else ""
        if raw.isdigit() and int(raw) > 0:
            ttl = min(int(raw) - now - STREAM_EXPIRY_SAFETY_SECONDS, STREAM_CACHE_MAX_TTL_SECONDS)
    except ValueError:
        pass
    if live:
        ttl = min(ttl, STREAM_CACHE_LIVE_MAX_TTL_SECONDS)
    return max(ttl, 0.0)


def normalize_playlist_url(value: str) -> str:
    """A playlist, a channel id or a channel link as a link yt-dlp lists the videos of.

    ``UC...`` and ``/channel/UC...`` become the uploads playlist (``UU...``). ``/@name``,
    ``/c/name`` and ``/user/name`` get ``/videos``, because yt-dlp lists the *tabs* of a channel
    link otherwise. Everything else is returned as it was.
    """
    text = (value or "").strip()
    if _CHANNEL_ID_RE.match(text):
        return f"https://www.youtube.com/playlist?list=UU{text[2:]}"
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if "list" in parse_qs(parts.query) or not parts.scheme:
        return text
    match = _CHANNEL_PATH_RE.match(parts.path)
    if not match or match.group(1):
        return text
    channel = re.match(r"^/channel/(UC[\w-]{22})", parts.path)
    if channel:
        return f"https://www.youtube.com/playlist?list=UU{channel.group(1)[2:]}"
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}/videos"


def clean_error_message(error: BaseException) -> str:
    """The text of a yt-dlp error without colour codes and the ``ERROR:`` prefix."""
    text = _ANSI_RE.sub("", str(error) or error.__class__.__name__).strip()
    while text.upper().startswith("ERROR:"):
        text = text[6:].strip()
    return text or error.__class__.__name__


def is_auth_error(message: str) -> bool:
    lowered = (message or "").lower()
    return any(marker in lowered for marker in _AUTH_MARKERS)


def _deno_names() -> Tuple[str, ...]:
    return ("deno.exe", "deno") if os.name == "nt" else ("deno",)


def find_deno(configured: str = "") -> Optional[str]:
    """The path of a Deno executable, or None.

    Order: ``configured`` (a file or a folder), ``TTBOT_DENO_PATH``, the bot folder (and its
    ``deno`` subfolder), the folder of the running Python (the ``deno`` pip package installs
    its executable there; in a venv that is ``Scripts`` / ``bin``), then ``PATH``.
    """
    names = _deno_names()
    folders = [
        app_vars.directory,
        os.path.join(app_vars.directory, "deno"),
        os.path.dirname(os.path.abspath(sys.executable)),
    ]
    candidates: List[str] = []
    for hint in (configured, os.environ.get("TTBOT_DENO_PATH", "")):
        hint = os.path.expanduser((hint or "").strip())
        if not hint:
            continue
        if os.path.isdir(hint):
            candidates.extend(os.path.join(hint, name) for name in names)
        else:
            candidates.append(hint)
    for folder in folders:
        candidates.extend(os.path.join(folder, name) for name in names)
    for candidate in candidates:
        if os.path.isfile(candidate) and (os.name == "nt" or os.access(candidate, os.X_OK)):
            return candidate
    return shutil.which("deno")


def find_ffmpeg_location(configured: str = "") -> Optional[str]:
    """The FFmpeg the bot uses, for yt-dlp's ``ffmpeg_location``. None lets yt-dlp use ``PATH``."""
    try:
        return ffmpeg_locator.get_ffmpeg(configured)
    except ffmpeg_locator.FFmpegNotFoundError:
        return None


class _YtDlpLogger:
    """Sends yt-dlp's messages to the bot log. Errors are raised as exceptions, so they are
    only kept at debug level here (they would be logged twice otherwise)."""

    def debug(self, message: str) -> None:
        if not str(message).startswith("[debug]"):
            logger.debug("yt-dlp: %s", _ANSI_RE.sub("", str(message)))

    info = debug

    def warning(self, message: str) -> None:
        logger.warning("yt-dlp: %s", _ANSI_RE.sub("", str(message)))

    def error(self, message: str) -> None:
        logger.debug("yt-dlp error: %s", _ANSI_RE.sub("", str(message)))


# --------------------------------------------------------------------------- the client

class YtDlpClient:
    def __init__(
        self,
        cookie_file: str = "",
        ffmpeg_path: str = "",
        deno_path: str = "",
        socket_timeout: float = 15.0,
    ) -> None:
        self.cookie_file = (cookie_file or "").strip()
        self.ffmpeg_path = ffmpeg_path
        self.deno_path = deno_path
        self.socket_timeout = socket_timeout
        self._cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._cache_lock = threading.Lock()

    # ------------------------------------------------------------------ configuration

    def base_options(self, cookie_copy: Optional[str] = None) -> Dict[str, Any]:
        """The options every operation starts from. ``cookie_copy`` is the temporary copy of
        the cookie file (never the user's own file, which yt-dlp would write to)."""
        options: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": False,
            "noprogress": True,
            "logger": _YtDlpLogger(),
            "socket_timeout": self.socket_timeout,
            "noplaylist": True,
            "color": "never",
        }
        ffmpeg = find_ffmpeg_location(self.ffmpeg_path)
        if ffmpeg:
            options["ffmpeg_location"] = ffmpeg
        deno = find_deno(self.deno_path)
        if deno:
            options["js_runtimes"] = {"deno": {"path": deno}}
        if cookie_copy:
            options["cookiefile"] = cookie_copy
        return options

    @contextlib.contextmanager
    def _cookie_copy(self) -> Iterator[Optional[str]]:
        """A private temporary copy of the cookie file for one operation, removed afterwards.

        yt-dlp saves the cookie jar back to the file it was given, and on Windows a file that
        another process has open cannot be replaced. Working on a copy leaves the user's file
        untouched. Nothing about the cookies is logged.
        """
        source = self.cookie_file
        if not source or not os.path.isfile(source):
            yield None
            return
        handle, copy_path = tempfile.mkstemp(prefix="ttbot_cookies_", suffix=".txt")
        os.close(handle)
        try:
            try:
                shutil.copyfile(source, copy_path)
            except OSError as error:
                logger.warning("Could not read the cookie file, continuing without it: %s", error.__class__.__name__)
                yield None
                return
            yield copy_path
        finally:
            try:
                os.remove(copy_path)
            except OSError:
                pass

    def _run(self, options: Dict[str, Any], url: str, download: bool = False, process: bool = True) -> Dict[str, Any]:
        with self._cookie_copy() as cookie_copy:
            merged = {**self.base_options(cookie_copy), **options}
            try:
                with YoutubeDL(merged) as ydl:
                    info = ydl.extract_info(url, download=download, process=process)
            except errors.ServiceError:
                raise
            except Exception as error:  # yt-dlp raises several kinds (DownloadError, ExtractorError, ...)
                raise errors.ServiceError(clean_error_message(error)) from error
        if not info:
            raise errors.ServiceError("yt-dlp returned no information")
        return info

    # ------------------------------------------------------------------------ resolve

    def resolve(self, url: str = "", video_id: str = "") -> Dict[str, Any]:
        """Metadata and a playable media link of one video or broadcast.

        The result carries ``id``/``videoId``, ``title``, ``uploader``, ``duration``,
        ``is_live``, ``webpage_url``, ``url`` (the media link), ``http_headers``, ``protocol``
        and ``format`` (``"hls"`` for a playlist link, otherwise the file extension) and
        ``cache_expires_at_ms``.
        """
        key = video_id or extract_video_id(url) or url
        if not key:
            raise errors.InvalidArgumentError()
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        target = watch_url(video_id) if video_id else url
        info = self._run({"format": PLAYBACK_FORMAT, "skip_download": True}, target)
        resolved = self.stream_from_info(info)
        live = bool(resolved.get("is_live"))
        ttl = stream_cache_ttl_seconds(resolved["url"], live=live)
        if ttl > 0:
            resolved["cache_expires_at_ms"] = (time.time() + ttl) * 1000
            self._cache_put(key, resolved, ttl)
            vid = resolved.get("id")
            if vid and vid != key:
                self._cache_put(vid, resolved, ttl)
        return resolved

    def invalidate(self, url: str = "", video_id: str = "") -> None:
        keys = {video_id, extract_video_id(url), url}
        with self._cache_lock:
            for key in keys:
                if key:
                    self._cache.pop(key, None)

    def _cache_get(self, key: str) -> Optional[Dict[str, Any]]:
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            if entry[0] <= time.monotonic():
                del self._cache[key]
                return None
            return dict(entry[1])

    def _cache_put(self, key: str, value: Dict[str, Any], ttl: float) -> None:
        with self._cache_lock:
            self._cache[key] = (time.monotonic() + ttl, dict(value))
            while len(self._cache) > RESOLVE_CACHE_MAX_ENTRIES:
                self._cache.pop(next(iter(self._cache)))

    @staticmethod
    def stream_from_info(info: Dict[str, Any]) -> Dict[str, Any]:
        """Turn the information yt-dlp extracted (with the playback selector) into the
        dictionary the services use. Raises ServiceError when nothing can be played."""
        if info.get("_type") == "playlist":
            entries = [entry for entry in (info.get("entries") or []) if entry]
            if not entries:
                raise errors.ServiceError("The link does not lead to a video")
            info = entries[0]
        status = info.get("live_status")
        if status == "is_upcoming":
            raise errors.ServiceError("The live stream has not started yet")
        is_live = bool(info.get("is_live")) or status == "is_live"
        chosen: Dict[str, Any] = info
        requested = info.get("requested_formats")
        if requested:
            chosen = next(
                (fmt for fmt in requested if fmt.get("acodec") not in (None, "none")),
                requested[0],
            )
        if is_live and is_hls_protocol(chosen.get("protocol")):
            variant = pick_hls_variant(info.get("formats") or [])
            if variant is not None:
                chosen = variant
        media_url = chosen.get("url") or info.get("url")
        if not media_url:
            raise errors.ServiceError("yt-dlp returned no stream URL")
        protocol = chosen.get("protocol") or info.get("protocol") or ""
        video_id = info.get("id") or ""
        headers = dict(chosen.get("http_headers") or info.get("http_headers") or {})
        return {
            "id": video_id,
            "videoId": video_id,
            "title": info.get("title") or "",
            "uploader": info.get("uploader") or info.get("channel") or "",
            "duration": info.get("duration") or 0,
            "is_live": is_live,
            "webpage_url": info.get("webpage_url") or (watch_url(video_id) if video_id else ""),
            "url": media_url,
            "http_headers": headers,
            "protocol": protocol,
            "ext": chosen.get("ext") or info.get("ext") or "",
            "format": "hls" if is_hls_protocol(protocol) else (chosen.get("ext") or info.get("ext") or ""),
        }

    # ----------------------------------------------------------------------- playlist

    def playlist(self, url: str) -> Dict[str, Any]:
        """The videos of a playlist or a channel: ``{"title", "uploader", "entries": [...]}``."""
        target = normalize_playlist_url(url)
        info = self._run(
            {"extract_flat": "in_playlist", "skip_download": True, "noplaylist": False},
            target,
        )
        title = info.get("title") or ""
        uploader = info.get("uploader") or info.get("channel") or ""
        entries: List[Dict[str, Any]] = []
        for entry in info.get("entries") or []:
            if not entry:
                continue
            vid = entry.get("id") or ""
            if not VIDEO_ID_RE.match(vid):
                continue
            entries.append(
                {
                    "id": vid,
                    "videoId": vid,
                    "title": entry.get("title") or "",
                    "uploader": entry.get("uploader") or entry.get("channel") or uploader,
                    "duration": entry.get("duration") or 0,
                    "webpage_url": watch_url(vid),
                }
            )
        return {"id": info.get("id") or "", "title": title, "uploader": uploader, "entries": entries}

    # ---------------------------------------------------------------------- download

    def download(self, url: str, file_path: str, video: bool = False) -> str:
        """Download ``url`` to ``file_path`` and return the path.

        The file is made in a private temporary folder beside the target and moved into place
        at the end, so the name is exactly ``file_path`` (never ``name.mp3.mp3``), a failed
        download leaves nothing behind, and a file that exists already is replaced.
        """
        directory = os.path.dirname(os.path.abspath(file_path)) or "."
        os.makedirs(directory, exist_ok=True)
        workdir = tempfile.mkdtemp(prefix=".ttbot_dl_", dir=directory)
        try:
            options = self.download_options(os.path.join(workdir, "download.%(ext)s"), file_path, video)
            info = self._run(options, url, download=True)
            produced = self._produced_file(info, workdir)
            if not produced:
                raise errors.ServiceError("yt-dlp did not produce a file")
            os.replace(produced, file_path)
            return file_path
        except errors.ServiceError:
            raise
        except OSError as error:
            raise errors.ServiceError(f"Could not save the download: {error}") from error
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    @staticmethod
    def download_options(template: str, file_path: str, video: bool) -> Dict[str, Any]:
        options: Dict[str, Any] = {"outtmpl": {"default": template}, "skip_download": False}
        if video:
            options["format"] = VIDEO_DOWNLOAD_FORMAT
            options["merge_output_format"] = "mp4"
            options["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}]
        else:
            codec = _AUDIO_EXTENSION_TO_CODEC.get(os.path.splitext(file_path)[1].lower(), "mp3")
            options["format"] = AUDIO_DOWNLOAD_FORMAT
            options["postprocessors"] = [
                {"key": "FFmpegExtractAudio", "preferredcodec": codec, "preferredquality": "0" if codec == "mp3" else "5"}
            ]
        return options

    @staticmethod
    def _produced_file(info: Dict[str, Any], workdir: str) -> str:
        for item in info.get("requested_downloads") or []:
            path = item.get("filepath")
            if path and os.path.isfile(path):
                return path
        files = sorted(
            (os.path.join(workdir, name) for name in os.listdir(workdir) if not name.endswith((".part", ".ytdl"))),
            key=os.path.getmtime,
            reverse=True,
        )
        return files[0] if files else ""


def pick_hls_variant(formats: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The HLS variant of a broadcast that costs the least to listen to: an audio-only one when
    there is one, otherwise the lowest bit rate that still carries sound. FFmpeg would
    otherwise take a large video variant to play sound."""
    with_sound = [
        fmt for fmt in formats
        if is_hls_protocol(fmt.get("protocol")) and fmt.get("url") and fmt.get("acodec") != "none"
    ]
    if not with_sound:
        return None
    audio_only = [fmt for fmt in with_sound if fmt.get("vcodec") in (None, "none")]
    pool = audio_only or with_sound

    def rate(fmt: Dict[str, Any]) -> float:
        value = fmt.get("tbr") or fmt.get("abr") or 0
        return float(value) if value and value > 0 else float("inf")

    return sorted(pool, key=rate)[0]
