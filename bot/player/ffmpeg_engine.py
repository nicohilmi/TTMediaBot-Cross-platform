"""FFmpeg based audio engine.

FFmpeg decodes any local file or network stream to raw PCM (48 kHz, stereo,
signed 16 bit) on its standard output. A small pipeline of threads then hands
that PCM, paced in real time, to an *audio sink*. In TTMediaBot the sink is the
TeamTalk virtual sound device, so no sound card, PulseAudio or virtual audio
cable is needed and the very same code runs on Windows and Linux.

    ffmpeg --stdout--> reader thread --queue--> pump thread --> sink
                          (stderr thread parses duration / metadata / errors)

The engine replaces what libmpv used to do for the bot: play, pause, stop,
seek, volume, playback speed and end-of-file notifications.
"""

from __future__ import annotations

import array
import logging
import queue
import re
import subprocess
import sys
import threading
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from bot.ffmpeg_locator import hidden_process_kwargs

try:  # numpy is optional: it only makes volume scaling cheaper.
    import numpy as _np
except Exception:  # pragma: no cover - depends on the environment
    _np = None

SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2  # bytes, signed 16 bit
FRAME_MS = 20
FRAME_SECONDS = FRAME_MS / 1000.0
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000
FRAME_BYTES = FRAME_SAMPLES * CHANNELS * SAMPLE_WIDTH

# How far ahead of real time frames are handed to the sink. A small lead hides
# scheduler jitter (Windows timers are coarse) while keeping volume changes and
# pause responsive.
SINK_LEAD_SECONDS = 0.12
# Frames that must be buffered before playback of a (re)started stream begins.
PREBUFFER_FRAMES = 10
# Silence (stalled network) longer than this releases the sink.
UNDERRUN_RELEASE_SECONDS = 1.0
# A frame that reaches the sink later than this behind schedule is an audible
# stutter on the receiving side (the sink gets a burst after a gap).
LATE_FRAME_THRESHOLD_SECONDS = 0.06
# After an underrun, wait for this long at most to rebuild the prebuffer, instead
# of resuming with one frame in hand and stalling again on the next one.
REBUFFER_MAX_SECONDS = 2.0
# Stall warnings from one stream are spaced out at least this much.
STALL_LOG_INTERVAL_SECONDS = 5.0
# A frame this far behind its schedule means the timeline itself is lost (a long stall of the
# pump or of the sink): the schedule is started again instead of racing to catch up.
TIMELINE_RESET_LATENESS_SECONDS = 0.5
# A sink write slower than this (one whole frame) is counted as the sink blocking the pump.
SINK_BLOCK_THRESHOLD_SECONDS = FRAME_SECONDS
# ffmpeg stderr lines that explain a stall (reconnects, resets, timeouts).
_NETWORK_NOTICE_RE = re.compile(
    r"reconnect|connection (?:reset|aborted|timed out|refused)|operation timed out"
    r"|http error|server returned|error in the pull|input/output error"
    r"|wsaeconnreset|error number -?10054|broken pipe|\[tls @",
    re.IGNORECASE,
)
# A notice that says the request is lost for good: the server refused it (ffmpeg does not retry
# 401 / 403 / 404) or says in words that the reconnect failed. ffmpeg has no fixed text for a
# reconnect that fails; that case reaches the log for certain through the exit of the process
# ("Playback ended with an error") and through the start watchdog.
_FATAL_NOTICE_RE = re.compile(
    r"http error (?:401|403|404)\b|server returned (?:401|403|404)\b"
    r"|(?:failed to|could not|unable to|cannot) reconnect|reconnect(?:ion|ing)? (?:failed|error)",
    re.IGNORECASE,
)
# ffmpeg's own announcement that it is retrying (the text after "error=" says why).
_RECONNECT_NOTICE_RE = re.compile(r"will reconnect", re.IGNORECASE)
# Another HTTP refusal (429, 5xx ...) without a retry announcement: ffmpeg does not retry it.
_HTTP_STATUS_NOTICE_RE = re.compile(r"(?:http error|server returned)\s+(\d{3})", re.IGNORECASE)
# The same, but written the way ffmpeg words a 5xx: "Server returned 5XX Server Error".
_HTTP_5XX_WORDING_RE = re.compile(r"server returned 5xx", re.IGNORECASE)
# What must never reach a log: a link with its query (signatures, tokens, expiry), and the value of
# a credential header or parameter.
_URL_RE = re.compile(r"(https?)://(?:[^\s/@'\"<>]*@)?([^\s/'\"<>]+)[^\s'\"<>]*", re.IGNORECASE)
_SECRET_HEADER_RE = re.compile(
    r"(?i)\b(cookie|set-cookie|authorization|proxy-authorization)\b(\s*:\s*).*"
)
_SECRET_PARAM_RE = re.compile(
    r"(?i)\b(token|signature|sig|key|x-goog-[\w-]+|\w*sid)\b(\s*[:=]\s*)[^\s&;,]+"
)
MAX_NETWORK_NOTICES_PER_STREAM = 20
# A playlist (HLS) stream whose playlist is served while its segments are refused keeps ffmpeg
# alive and silent: it never fails, so the player would never ask for a new link. The engine
# gives such a stream up itself, after this many refusals before any audio, or when no audio
# has arrived this long after the start.
PLAYLIST_DENIAL_LIMIT = 3
PLAYLIST_START_TIMEOUT_SECONDS = 25.0
WATCHDOG_INTERVAL_SECONDS = 0.5
_HTTP_DENIAL_RE = re.compile(r"HTTP error 40[13]\b", re.IGNORECASE)
# A fade-out falls by a fixed number of dB, i.e. along a straight line on the dB
# scale. Hearing is roughly logarithmic, so that sounds like an even, steady fade;
# a straight ramp of the amplitude seems to drop early and then linger.
FADE_RANGE_DB = 48.0
# A fade waits this much longer than its own length before giving up (a paused
# stream sends no audio, so the fade would never advance).
FADE_WAIT_MARGIN_SECONDS = 2.0

# How a fade-out ended (see FFmpegEngine.fade_out_and_stop).
FADE_DONE = "done"  # reached silence and the stream was stopped
FADE_TIMEOUT = "timeout"  # did not finish in time (e.g. paused); stream stopped
FADE_ENDED = "ended"  # the track finished by itself during the fade
FADE_STOPPED = "stopped"  # somebody else stopped the engine during the fade
FADE_SUPERSEDED = "superseded"  # new playback (play / seek / speed) took over
FADE_IDLE = "idle"  # nothing audible to fade: no stream, or it was paused

END_EOF = "eof"
END_ERROR = "error"

_DURATION_RE = re.compile(r"^\s*Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_METADATA_RE = re.compile(r"^\s{4}(\S.*?)\s*:\s?(.*)$")

_HTTP_OPTIONS_CACHE: Dict[str, Set[str]] = {}
_HTTP_OPTIONS_LOCK = threading.Lock()
_HLS_OPTIONS_CACHE: Dict[str, Set[str]] = {}
_HLS_OPTIONS_LOCK = threading.Lock()


def volume_to_gain(volume: float, curve: str = "cubic") -> float:
    """Map the bot volume (0-100) to a linear amplitude factor.

    libmpv scaled its volume cubically, so the default ``cubic`` curve keeps the
    loudness of every existing volume setting (50 stays 50). Use ``linear`` for
    a straight percentage.
    """
    fraction = max(float(volume), 0.0) / 100.0
    return fraction ** 3 if curve == "cubic" else fraction


def tempo_filters(speed: float) -> List[str]:
    """atempo filters for a playback speed. Each factor stays in 0.5-2.0 so old
    FFmpeg versions (which cap atempo at 2.0) work too."""
    if abs(speed - 1.0) < 0.001:
        return []
    filters: List[str] = []
    remaining = speed
    while remaining > 2.0:
        filters.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5:
        filters.append("atempo=0.5")
        remaining /= 0.5
    filters.append("atempo={:.4f}".format(remaining))
    return filters


def apply_gain(frame: bytes, previous: float, target: float) -> bytes:
    """Scale a block of s16le PCM, ramping linearly from ``previous`` to
    ``target`` so volume steps (fades) do not click."""
    usable = len(frame) - (len(frame) % (CHANNELS * SAMPLE_WIDTH))
    if usable != len(frame):
        frame = frame[:usable]
    if not frame or (previous == 1.0 and target == 1.0):
        return frame
    if _np is not None:
        samples = _np.frombuffer(frame, dtype="<i2").astype(_np.float32)
        if previous == target:
            samples *= target
        else:
            frames = samples.shape[0] // CHANNELS
            ramp = _np.linspace(previous, target, frames, endpoint=False, dtype=_np.float32)
            samples = (samples.reshape(frames, CHANNELS) * ramp[:, None]).reshape(-1)
        _np.clip(samples, -32768, 32767, out=samples)
        return samples.astype("<i2").tobytes()
    pcm = array.array("h")
    pcm.frombytes(frame)
    if sys.byteorder == "big":
        pcm.byteswap()
    scaled = array.array(
        "h", [max(-32768, min(32767, int(sample * target))) for sample in pcm]
    )
    if sys.byteorder == "big":
        scaled.byteswap()
    return scaled.tobytes()


def _supported_http_options(ffmpeg_path: str) -> Set[str]:
    """Names of the HTTP protocol options this ffmpeg build understands.

    Passing an option an older ffmpeg does not know makes it exit with an
    error, so optional flags are only added when they are listed.
    """
    with _HTTP_OPTIONS_LOCK:
        cached = _HTTP_OPTIONS_CACHE.get(ffmpeg_path)
        if cached is not None:
            return cached
    names: Set[str] = set()
    try:
        result = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-h", "protocol=http"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=15,
            **hidden_process_kwargs(),
        )
        text = result.stdout.decode("utf-8", errors="replace")
        names = set(re.findall(r"^\s+-([a-z_]+)\s", text, flags=re.MULTILINE))
    except (OSError, subprocess.SubprocessError) as error:
        logging.warning(f"[FFmpeg] Could not query HTTP options: {error}")
    with _HTTP_OPTIONS_LOCK:
        _HTTP_OPTIONS_CACHE[ffmpeg_path] = names
    return names


def _supported_hls_options(ffmpeg_path: str) -> Set[str]:
    """Names of the options of the HLS *demuxer* this ffmpeg build understands.

    ``extension_picky`` (January 2025) and ``allowed_segment_extensions`` (May 2025) are newer
    than many FFmpeg builds, and one is found without the other. An option the build does not
    know makes ffmpeg refuse the whole input ("Option not found"), so each one is only passed
    when it is listed. An empty result (the query failed) means: pass none of them.
    """
    with _HLS_OPTIONS_LOCK:
        cached = _HLS_OPTIONS_CACHE.get(ffmpeg_path)
        if cached is not None:
            return cached
    names: Set[str] = set()
    try:
        result = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-h", "demuxer=hls"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=15,
            **hidden_process_kwargs(),
        )
        text = result.stdout.decode("utf-8", errors="replace")
        names = set(re.findall(r"^\s+-([a-z_]+)\s", text, flags=re.MULTILINE))
    except (OSError, subprocess.SubprocessError) as error:
        logging.warning(f"[FFmpeg] Could not query HLS options: {error}")
    with _HLS_OPTIONS_LOCK:
        _HLS_OPTIONS_CACHE[ffmpeg_path] = names
    return names


# A link that is an HLS playlist. ".m3u8" must end the path (or be followed by a separator), so a
# song called "x.m3u8.mp3" is not taken for a playlist. The other markers are the way YouTube
# names its manifests and playlists (hls_variant / hls_playlist / hls_chunk_host).
_HLS_PATH_RE = re.compile(r"\.m3u8?(?=$|[/?#&;,])", re.IGNORECASE)
_HLS_URL_MARKERS = ("/hls_variant/", "/hls_playlist/", "hls_chunk_host")
# Hosts whose playlists get the relaxed segment-extension check (see _relax_hls_extensions).
_TRUSTED_HLS_HOST_SUFFIXES = ("googlevideo.com", "youtube.com")


def is_hls_url(url: str) -> bool:
    """True when ``url`` is an HLS playlist.

    Deliberately strict. ``yt_live_broadcast`` and ``live=1`` also appear in YouTube links of live
    streams that are NOT HLS, and passing an HLS demuxer option to such an input makes ffmpeg fail
    with "Option not found". Those two markers therefore never decide on their own; the caller
    may say "this is HLS" explicitly when it knows (the YouTube service does for broadcasts).
    """
    if not url:
        return False
    lowered = url.lower()
    if not lowered.startswith(("http://", "https://")):
        return False
    try:
        path = urlsplit(lowered).path
    except ValueError:
        return False
    return bool(_HLS_PATH_RE.search(path)) or any(marker in lowered for marker in _HLS_URL_MARKERS)


def is_playlist_url(url: str) -> bool:
    """True when ``url`` is a playlist stream the start watchdog applies to.

    This is the same question as :func:`is_hls_url` (the one rule for what an HLS link is), named
    for what the watchdog cares about: a stream made of many small requests that can fail one by
    one while ffmpeg stays alive. Ordinary files, radio streams and local paths are not.
    """
    return is_hls_url(url)


def _is_trusted_hls_host(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == suffix or host.endswith("." + suffix) for suffix in _TRUSTED_HLS_HOST_SUFFIXES)


NOTICE_TRANSIENT = "transient"  # ffmpeg is retrying, or a blip that does not decide anything
NOTICE_FATAL = "fatal"  # the request is lost: refused by the server or the reconnect failed
NOTICE_HTTP = "http"  # another HTTP refusal that ffmpeg does not retry (429, 5xx ...)


def redact_notice(line: str) -> str:
    """``line`` without anything sensitive: links are cut to their host, credentials are masked."""
    line = _URL_RE.sub(lambda match: f"{match.group(1)}://{match.group(2)}/...", line)
    line = _SECRET_HEADER_RE.sub(lambda match: match.group(1) + match.group(2) + "***", line)
    return _SECRET_PARAM_RE.sub(lambda match: match.group(1) + match.group(2) + "***", line)


def classify_network_notice(line: str) -> Optional[Tuple[int, str]]:
    """How loudly to log one ffmpeg stderr line about the network: ``(log level, kind)``, or None.

    A notice alone does not say that the stream is in trouble: ffmpeg prints "Will reconnect"
    for every reset and carries on. So only what is final is a WARNING; a retry that is under way
    (including an HTTP 5xx that ffmpeg is going to retry) is DEBUG. Whether the stream really
    stopped is reported where it is known: the process exit, the start watchdog and the stall
    log. The status of an HTTP error and the retry that follows it decide, never the words
    "HTTP error" alone.
    """
    if not _NETWORK_NOTICE_RE.search(line):
        return None
    if _FATAL_NOTICE_RE.search(line):
        return logging.WARNING, NOTICE_FATAL
    if _RECONNECT_NOTICE_RE.search(line):
        return logging.DEBUG, NOTICE_TRANSIENT
    status = _HTTP_STATUS_NOTICE_RE.search(line)
    if status or _HTTP_5XX_WORDING_RE.search(line):
        return logging.WARNING, NOTICE_HTTP
    if re.search(r"http error|server returned", line, re.IGNORECASE):
        return logging.INFO, NOTICE_HTTP  # no status: unknown, not proof of anything
    return logging.DEBUG, NOTICE_TRANSIENT


class AudioSink:
    """Where decoded PCM goes. Implemented by the TeamTalk wrapper."""

    def write(self, pcm: bytes, sample_rate: int, channels: int) -> bool:
        raise NotImplementedError

    def end(self) -> None:
        raise NotImplementedError


class _Request:
    __slots__ = ("url", "headers", "user_agent", "hls")

    def __init__(
        self,
        url: str,
        headers: Optional[Dict[str, str]],
        user_agent: Optional[str],
        hls: Optional[bool] = None,
    ) -> None:
        self.url = url
        self.headers = dict(headers or {})
        self.user_agent = user_agent
        # True / False when the caller knows whether the link is an HLS playlist,
        # None to decide from the link itself.
        self.hls = hls


class _PumpTimeline:
    """When each frame of the pump has to reach the sink. Times are ``time.monotonic()`` values.

    The sink is meant to hold about ``SINK_LEAD_SECONDS`` of audio ahead of real time, which hides
    scheduler jitter. So frame N is *presented* at ``start + N * FRAME_SECONDS`` and has to be
    *submitted* ``SINK_LEAD_SECONDS`` earlier. For the first frames that moment lies before the
    timeline even began: nothing could have been submitted then, so those frames are due as soon
    as the timeline starts (a short burst that builds the lead) and are never "late" because of
    the lead itself. From frame ``SINK_LEAD_SECONDS / FRAME_SECONDS`` on, one frame is due every
    ``FRAME_SECONDS``.

    ``reset()`` drops the anchor (pause, underrun, empty buffer); the next frame starts a new
    timeline at its own arrival time, so a gap never turns into a row of late frames.
    """

    __slots__ = ("_start", "_sent", "resets")

    def __init__(self) -> None:
        self._start: Optional[float] = None
        self._sent = 0
        self.resets = 0

    @property
    def anchored(self) -> bool:
        return self._start is not None

    def reset(self) -> None:
        """Forget the anchor: the next ``due()`` starts a new timeline."""
        if self._start is not None:
            self.resets += 1
        self._start = None
        self._sent = 0

    def due(self, now: float) -> float:
        """The moment the next frame has to be submitted (starts the timeline when needed)."""
        if self._start is None:
            self._start, self._sent = now, 0
        presentation = self._start + self._sent * FRAME_SECONDS
        return max(presentation - SINK_LEAD_SECONDS, self._start)

    def advance(self) -> None:
        self._sent += 1


class _PumpStats:
    """Cheap counters that tell apart the three ways audio goes wrong in the pump.

    * underrun: ffmpeg did not deliver decoded audio (kept on the session: ``underruns``);
    * timeline lag: a frame reached the sink behind its schedule (``late_frames``);
    * sink blocking: ``sink.write`` itself took long (``sink_slow_writes``).

    Only the pump thread writes here, with a few additions per frame and no allocation, so it
    never gets in the way of the audio. Nothing is logged per frame.
    """

    __slots__ = (
        "frames", "queue_high_water", "queue_depth_sum", "queue_samples", "get_wait_total",
        "get_wait_max", "writes", "write_total", "write_max", "sink_call_max", "sink_slow_writes",
        "gap_max", "last_write_at", "resets", "reset_reasons",
    )

    def __init__(self) -> None:
        self.frames = 0
        self.queue_high_water = 0
        self.queue_depth_sum = 0
        self.queue_samples = 0
        self.get_wait_total = 0.0
        self.get_wait_max = 0.0
        self.writes = 0
        self.write_total = 0.0
        self.write_max = 0.0
        self.sink_call_max = 0.0
        self.sink_slow_writes = 0
        self.gap_max = 0.0
        self.last_write_at: Optional[float] = None
        self.resets = 0
        self.reset_reasons: Dict[str, int] = {}

    def note_wait(self, waited: float) -> None:
        """The decode queue stayed empty for ``waited`` seconds (a ``get`` that timed out)."""
        self.get_wait_total += waited
        if waited > self.get_wait_max:
            self.get_wait_max = waited

    def note_get(self, waited: float, depth: int) -> None:
        """One frame taken from the decode queue after ``waited`` seconds; ``depth`` were queued."""
        self.note_wait(waited)
        if depth > self.queue_high_water:
            self.queue_high_water = depth
        self.queue_depth_sum += depth
        self.queue_samples += 1

    def note_write(self, started: float, finished: float, sink_call: float = 0.0) -> None:
        """One frame handed to the sink between ``started`` and ``finished``.

        ``sink_call`` is the part spent inside ``sink.write`` itself (0 when not measured). The
        gap is the time between two consecutive writes; it is not counted across a reset
        (``break_gap``), where a pause or an underrun is expected to leave a hole.
        """
        duration = finished - started
        self.frames += 1
        self.writes += 1
        self.write_total += duration
        if duration > self.write_max:
            self.write_max = duration
        if sink_call > self.sink_call_max:
            self.sink_call_max = sink_call
        if max(duration, sink_call) >= SINK_BLOCK_THRESHOLD_SECONDS:
            self.sink_slow_writes += 1
        if self.last_write_at is not None:
            gap = started - self.last_write_at
            if gap > self.gap_max:
                self.gap_max = gap
        self.last_write_at = finished

    def break_gap(self) -> None:
        self.last_write_at = None

    def note_reset(self, reason: str) -> None:
        self.resets += 1
        self.reset_reasons[reason] = self.reset_reasons.get(reason, 0) + 1

    def describe(self) -> str:
        average = self.queue_depth_sum / self.queue_samples if self.queue_samples else 0.0
        reasons = ", ".join(f"{name}={count}" for name, count in sorted(self.reset_reasons.items()))
        return (
            f"queue depth avg {average:.0f} / peak {self.queue_high_water} frames, "
            f"waits for decoded audio max {self.get_wait_max * 1000:.0f} ms "
            f"(total {self.get_wait_total * 1000:.0f} ms), "
            f"sink write max {self.write_max * 1000:.1f} ms "
            f"(inside sink.write {self.sink_call_max * 1000:.1f} ms, {self.sink_slow_writes} slow), "
            f"longest gap between writes {self.gap_max * 1000:.0f} ms, "
            f"{self.resets} timeline resets" + (f" ({reasons})" if reasons else "")
        )


class _Session:
    """One running ffmpeg process and its threads."""

    def __init__(
        self, session_id: int, start: float, speed: float, buffer_frames: int, playlist: bool = False
    ):
        self.id = session_id
        # Playlist (HLS) stream: the start watchdog applies (see PLAYLIST_DENIAL_LIMIT).
        self.playlist = playlist
        self.http_denials = 0
        self.stream_ready = False  # ffmpeg reported an audio stream
        self.abort_reason = ""  # set when the watchdog gives the stream up
        self.started_at = time.monotonic()
        self.start_offset = start
        self.speed = speed
        self.proc: Optional[subprocess.Popen] = None
        self.buffer: "queue.Queue[Optional[bytes]]" = queue.Queue(maxsize=buffer_frames)
        self.cancelled = threading.Event()
        self.sent_frames = 0
        self.returncode: Optional[int] = None
        self.duration: Optional[float] = None
        self.metadata: Dict[str, str] = {}
        self.stderr_tail: Deque[str] = deque(maxlen=40)
        self.audio_started = False
        # Stall statistics, logged because a stutter would otherwise leave no trace.
        self.underruns = 0
        self.underrun_seconds = 0.0
        self.late_frames = 0
        self.max_late = 0.0
        self.last_late_log = 0.0
        self.stats = _PumpStats()
        self.network_notices = 0  # notices logged as WARNING (capped)
        self.transient_notices = 0  # notices of a retry or a blip (logged at DEBUG, capped)
        self.reconnects = 0  # "Will reconnect" lines: retries ffmpeg announced
        self.threads: List[threading.Thread] = []
        self.pump_thread: Optional[threading.Thread] = None

    @property
    def position(self) -> float:
        return self.start_offset + self.sent_frames * FRAME_SECONDS * self.speed


class _Fade:
    """A fade-out in progress. The pump advances it by one frame at a time."""

    def __init__(self, session_id: int, frames: int) -> None:
        self.session_id = session_id
        self.total = max(int(frames), 1)
        self.sent = 0
        self.outcome: Optional[str] = None
        self.done = threading.Event()
        self._lock = threading.Lock()

    def finish(self, outcome: str) -> None:
        """Record how the fade ended (the first outcome wins) and wake waiters."""
        with self._lock:
            if self.outcome is None:
                self.outcome = outcome
        self.done.set()

    def next_multiplier(self) -> float:
        """Gain factor for the next frame: close to 1.0 first, 0.0 at the end."""
        self.sent += 1
        if self.sent >= self.total:
            self.finish(FADE_DONE)
            return 0.0
        return 10.0 ** (-FADE_RANGE_DB * self.sent / self.total / 20.0)


class FFmpegEngine:
    def __init__(
        self,
        ffmpeg_path: str,
        sink: AudioSink,
        *,
        buffer_seconds: float = 5.0,
        network_timeout: float = 30.0,
        volume_curve: str = "cubic",
        on_end: Optional[Callable[[str, str], None]] = None,
        on_event: Optional[Callable[[str], None]] = None,
        on_metadata: Optional[Callable[[str, Any], None]] = None,
    ) -> None:
        self._ffmpeg = ffmpeg_path
        self._sink = sink
        self._buffer_frames = max(int(buffer_seconds * 1000 / FRAME_MS), PREBUFFER_FRAMES * 2)
        self._network_timeout = max(float(network_timeout), 1.0)
        self._volume_curve = volume_curve
        self._on_end = on_end
        self._on_event = on_event
        self._on_metadata = on_metadata

        self._op_lock = threading.RLock()  # serialises play/stop/seek
        self._lock = threading.Lock()  # guards _session
        self._session: Optional[_Session] = None
        self._session_counter = 0
        self._request: Optional[_Request] = None
        self._run_event = threading.Event()
        self._run_event.set()
        self._volume = 100.0
        self._speed = 1.0
        self._last_gain = volume_to_gain(self._volume, self._volume_curve)
        self._sink_lock = threading.Lock()
        self._sink_open = False
        self._sink_failing = False
        self._dropped_frames = 0
        self._sink_last_warning = 0.0
        self._sink_exceptions = 0
        self._closed = False
        self._last_position = 0.0
        self._fade: Optional[_Fade] = None
        # Time source and wait of the pump; tests replace them with a controllable clock.
        self._clock: Callable[[], float] = time.monotonic
        self._sink_call_seconds = 0.0  # length of the last sink.write call (pump thread only)

    # ------------------------------------------------------------------ state

    @property
    def last_position(self) -> float:
        """Position (seconds) reached by the stream that ended most recently."""
        return self._last_position

    @property
    def volume(self) -> float:
        return self._volume

    @volume.setter
    def volume(self, value: float) -> None:
        self._volume = max(float(value), 0.0)

    @property
    def speed(self) -> float:
        return self._speed

    @property
    def paused(self) -> bool:
        return not self._run_event.is_set()

    @property
    def idle(self) -> bool:
        """True when no stream is loaded (never started, stopped or finished)."""
        with self._lock:
            return self._session is None

    @property
    def position(self) -> float:
        with self._lock:
            session = self._session
        return session.position if session else 0.0

    @property
    def duration(self) -> Optional[float]:
        """Length in seconds, or None for live streams / not yet known."""
        with self._lock:
            session = self._session
        return session.duration if session else None

    @property
    def metadata(self) -> Dict[str, str]:
        with self._lock:
            session = self._session
        return dict(session.metadata) if session else {}

    @property
    def media_title(self) -> str:
        metadata = self.metadata
        for key in ("title", "TITLE", "StreamTitle", "icy-name", "name"):
            if metadata.get(key):
                return metadata[key]
        return ""

    # --------------------------------------------------------------- control

    def play(
        self,
        url: str,
        start: float = 0.0,
        headers: Optional[Dict[str, str]] = None,
        user_agent: Optional[str] = None,
        hls: Optional[bool] = None,
    ) -> None:
        """Start playing ``url`` (replacing whatever is playing). Never blocks
        on the network; failures are reported through ``on_end``.

        ``hls`` says whether ``url`` is an HLS playlist when the caller knows (a live
        broadcast from yt-dlp); ``None`` decides from the link."""
        with self._op_lock:
            if self._closed:
                return
            self._request = _Request(url, headers, user_agent, hls)
            self._run_event.set()
            self._start_session(max(start, 0.0))

    def pause(self) -> None:
        self._run_event.clear()

    def resume(self) -> None:
        self._run_event.set()

    def stop(self) -> None:
        """Stop playback silently (no end notification)."""
        with self._op_lock:
            with self._lock:
                session, self._session = self._session, None
            self._request = None
            self._cancel_fade(FADE_STOPPED)
            self._run_event.set()
            if session:
                self._kill(session)
            self._close_sink()

    def fade_out_and_stop(self, duration: float) -> str:
        """Fade the stream to silence over ``duration`` seconds, then stop it.

        Blocks the calling thread for the length of the fade; other threads stay
        free to act (a new ``play`` or a ``stop`` ends the fade at once). The
        volume setting is not touched: the fade is a separate gain factor that is
        dropped together with the stream. Returns one of the ``FADE_*`` outcomes.
        The stream is stopped here for ``FADE_DONE`` and ``FADE_TIMEOUT``; for
        ``FADE_SUPERSEDED`` a newer stream owns the engine and is left alone.
        """
        with self._op_lock:
            with self._lock:
                session = self._session
            if (
                session is None
                or self._closed
                or duration <= 0
                or not self._run_event.is_set()
            ):
                return FADE_IDLE
            fade = _Fade(session.id, int(duration / FRAME_SECONDS))
            previous, self._fade = self._fade, fade
        if previous is not None:
            previous.finish(FADE_SUPERSEDED)
        fade.done.wait(duration + FADE_WAIT_MARGIN_SECONDS)
        outcome = fade.outcome or FADE_TIMEOUT
        if outcome in (FADE_DONE, FADE_TIMEOUT):
            # Stop only if nothing replaced this fade since it finished, so a
            # track started in that instant is never cut off.
            with self._op_lock:
                if self._fade is fade:
                    self.stop()
                else:
                    with self._lock:
                        outcome = (
                            FADE_SUPERSEDED if self._session is not None else FADE_STOPPED
                        )
        return outcome

    def _cancel_fade(self, outcome: str) -> None:
        fade, self._fade = self._fade, None
        if fade is not None:
            fade.finish(outcome)

    def close(self) -> None:
        self._closed = True
        self.stop()

    def seek(self, delta: float, force: bool = False) -> bool:
        """Seek relative to the current position.

        Returns False when nothing is playing or the stream cannot be seeked.
        Streams with an unknown length (live radio) are only seeked with
        ``force=True``, for sources the caller knows to be seekable.
        """
        with self._op_lock:
            with self._lock:
                session = self._session
            if session is None or self._request is None:
                return False
            if session.duration is None and not force:
                return False
            return self._restart_at(session.position + delta, session.duration)

    def set_speed(self, speed: float, force: bool = False) -> None:
        """Change the playback speed. A running seekable stream restarts at its
        current position; otherwise the speed applies from the next start."""
        with self._op_lock:
            self._speed = speed
            with self._lock:
                session = self._session
            if session is None or self._request is None:
                return
            if session.duration is None and not force:
                return
            self._restart_at(session.position, session.duration)

    # -------------------------------------------------------------- internals

    def _restart_at(self, position: float, duration: Optional[float]) -> bool:
        position = max(position, 0.0)
        if duration is not None:
            position = min(position, duration)
        self._start_session(position)
        return True

    def _emit(self, name: str) -> None:
        if self._on_event:
            try:
                self._on_event(name)
            except Exception:
                logging.error("[FFmpeg] event callback failed", exc_info=True)

    def _build_command(self, request: _Request, start: float, speed: float) -> List[str]:
        cmd = [self._ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info"]
        lowered = request.url.lower()
        if lowered.startswith(("http://", "https://")):
            supported = _supported_http_options(self._ffmpeg)
            if request.user_agent and "user_agent" in supported:
                cmd += ["-user_agent", request.user_agent]
            if request.headers and "headers" in supported:
                header_text = "".join(
                    "{}: {}\r\n".format(
                        str(key).replace("\r", "").replace("\n", ""),
                        str(value).replace("\r", "").replace("\n", ""),
                    )
                    for key, value in request.headers.items()
                    if str(key).lower() != "user-agent"
                )
                if header_text:
                    cmd += ["-headers", header_text]
            for flag, value in (
                ("reconnect", "1"),
                ("reconnect_streamed", "1"),
                ("reconnect_on_network_error", "1"),
                ("reconnect_delay_max", "5"),
            ):
                if flag in supported:
                    cmd += ["-" + flag, value]
            cmd += ["-rw_timeout", str(int(self._network_timeout * 1_000_000))]
            cmd += self._relaxed_hls_options(request)
        if start > 0.05:
            cmd += ["-ss", "{:.3f}".format(start)]
        cmd += ["-i", request.url, "-vn", "-sn", "-dn"]
        filters = tempo_filters(speed)
        if filters:
            cmd += ["-af", ",".join(filters)]
        cmd += [
            "-ac", str(CHANNELS),
            "-ar", str(SAMPLE_RATE),
            "-f", "s16le",
            "pipe:1",
        ]
        return cmd

    def _relaxed_hls_options(self, request: _Request) -> List[str]:
        """Options for a YouTube HLS playlist, and only for that.

        Since January 2025 the HLS demuxer refuses a segment whose link does not end in a known
        extension (``extension_picky``, the CVE-2023-6602 fix). YouTube's segment links often
        have none. These options are demuxer options: given to any other input (WebM, MP3, a
        radio stream) ffmpeg stops with "Option not found" and the song cannot be played. So they
        are added only for a link that is an HLS playlist, on a YouTube / Google Video host
        (the check stays on for playlists from anywhere else, which the users of the bot can
        type in), and each one only when this ffmpeg build lists it. They go before ``-i`` and
        the command has a single input, so they cannot reach another input.
        """
        is_hls = request.hls if request.hls is not None else is_hls_url(request.url)
        if not is_hls or not _is_trusted_hls_host(request.url):
            return []
        hls_options = _supported_hls_options(self._ffmpeg)
        options: List[str] = []
        for name, value in (
            ("extension_picky", "0"),
            ("allowed_extensions", "ALL"),
            ("allowed_segment_extensions", "ALL"),
        ):
            if name in hls_options:
                options += ["-" + name, value]
        # Deliberately no -reconnect_at_eof: it is an HTTP protocol option that treats the end of
        # an HTTP response as an error to reconnect from. The end of the response that carries an
        # .m3u8 manifest is normal, and the HLS demuxer re-requests the manifest by itself, so
        # reconnecting at EOF only made ffmpeg loop on the manifest and never reach the segments.
        return options

    def _start_session(self, start: float) -> None:
        request = self._request
        if request is None:
            return
        self._cancel_fade(FADE_SUPERSEDED)
        with self._lock:
            old, self._session = self._session, None
        if old:
            self._kill(old)
        self._session_counter += 1
        playlist = request.hls if request.hls is not None else is_playlist_url(request.url)
        session = _Session(
            self._session_counter, start, self._speed, self._buffer_frames, playlist=bool(playlist)
        )
        cmd = self._build_command(request, start, self._speed)
        logging.debug("[FFmpeg] Starting: %s", self._printable(cmd))
        try:
            session.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=FRAME_BYTES * 8,
                **hidden_process_kwargs(),
            )
        except OSError as error:
            logging.error(f"[FFmpeg] Could not start '{self._ffmpeg}': {error}")
            self._notify_end_async(END_ERROR, str(error))
            return
        self._last_gain = volume_to_gain(self._volume, self._volume_curve)
        with self._lock:
            self._session = session
        self._emit("start-file")
        for name, target in (
            ("FFmpegStderr", self._read_stderr),
            ("FFmpegReader", self._read_stdout),
            ("FFmpegPump", self._pump),
        ):
            thread = threading.Thread(target=target, args=(session,), name=name, daemon=True)
            session.threads.append(thread)
            if name == "FFmpegPump":
                session.pump_thread = thread
            thread.start()
        if session.playlist:
            watchdog = threading.Thread(
                target=self._watch_start, args=(session,), name="FFmpegWatchdog", daemon=True
            )
            session.threads.append(watchdog)
            watchdog.start()

    @staticmethod
    def _printable(cmd: List[str]) -> str:
        safe: List[str] = []
        skip_next = False
        for part in cmd:
            if skip_next:
                safe.append("<hidden>")
                skip_next = False
                continue
            safe.append(part)
            if part == "-headers":
                skip_next = True
        return " ".join(safe)

    def _kill(self, session: _Session) -> None:
        session.cancelled.set()
        proc = session.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
            except OSError:
                pass
        current = threading.current_thread()
        for thread in session.threads:
            if thread is not current:
                thread.join(timeout=1.0)
        for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass

    def _notify_end_async(self, reason: str, error: str) -> None:
        if not self._on_end:
            return

        def run() -> None:
            try:
                self._on_end(reason, error)
            except Exception:
                logging.error("[FFmpeg] end callback failed", exc_info=True)

        threading.Thread(target=run, name="FFmpegEnd", daemon=True).start()

    # ---------------------------------------------------------------- threads

    def _read_stderr(self, session: _Session) -> None:
        proc = session.proc
        in_input = False
        in_metadata = False
        metadata_done = False
        audio_seen = False
        try:
            for raw in iter(proc.stderr.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line.strip():
                    continue
                if session.playlist and not audio_seen and _HTTP_DENIAL_RE.search(line):
                    session.http_denials += 1
                notice = classify_network_notice(line)
                line = redact_notice(line)
                session.stderr_tail.append(line)
                if notice is not None:
                    self._log_network_notice(session, line, *notice)
                if line.startswith("Input #0"):
                    in_input, in_metadata = True, False
                    continue
                if line.startswith(("Output #0", "Stream mapping")):
                    in_input = in_metadata = False
                    continue
                if not in_input:
                    continue
                if line.strip() == "Metadata:" and line.startswith("  ") and not line.startswith("   "):
                    in_metadata = True
                    continue
                duration_match = _DURATION_RE.match(line)
                if duration_match:
                    in_metadata = False
                    hours, minutes, seconds = duration_match.groups()
                    session.duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
                    continue
                if "Duration: N/A" in line:
                    in_metadata = False
                    session.duration = None
                    continue
                if line.lstrip().startswith("Stream #"):
                    in_metadata = False
                    if not audio_seen and "Audio:" in line:
                        audio_seen = True
                        session.stream_ready = True
                        self._emit("audio-reconfig")
                        if not metadata_done:
                            metadata_done = True
                            self._emit("file-loaded")
                            self._publish_metadata(session)
                    continue
                if in_metadata:
                    match = _METADATA_RE.match(line)
                    if match:
                        session.metadata[match.group(1).strip()] = match.group(2).strip()
        except (OSError, ValueError):
            pass

    @staticmethod
    def _log_network_notice(session: _Session, line: str, level: int, kind: str) -> None:
        """Log one (already redacted) network notice at the level its kind deserves."""
        text = line.strip()[:300]
        if _RECONNECT_NOTICE_RE.search(line):
            session.reconnects += 1
        if level >= logging.WARNING:
            if session.network_notices >= MAX_NETWORK_NOTICES_PER_STREAM:
                return
            session.network_notices += 1
            logging.log(level, f"[FFmpeg] Stream notice: {text}")
            return
        session.transient_notices += 1
        if session.transient_notices <= MAX_NETWORK_NOTICES_PER_STREAM:
            logging.log(level, f"[FFmpeg] Stream notice ({kind}): {text}")

    def _publish_metadata(self, session: _Session) -> None:
        if not self._on_metadata or session.cancelled.is_set():
            return
        title = ""
        for key in ("title", "TITLE", "StreamTitle", "icy-name", "name"):
            if session.metadata.get(key):
                title = session.metadata[key]
                break
        try:
            self._on_metadata("metadata", dict(session.metadata))
            if title:
                self._on_metadata("media-title", title)
        except Exception:
            logging.error("[FFmpeg] metadata callback failed", exc_info=True)

    def _read_stdout(self, session: _Session) -> None:
        proc = session.proc
        try:
            while not session.cancelled.is_set():
                data = proc.stdout.read(FRAME_BYTES)
                if not data:
                    break
                if len(data) < FRAME_BYTES:
                    data = data.ljust(FRAME_BYTES, b"\x00")
                if not self._put(session, data):
                    return
        except (OSError, ValueError):
            pass
        if session.cancelled.is_set():
            return
        try:
            session.returncode = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            session.returncode = proc.wait()
        self._put(session, None)

    @staticmethod
    def _put(session: _Session, item: Optional[bytes]) -> bool:
        while not session.cancelled.is_set():
            try:
                session.buffer.put(item, timeout=0.2)
                return True
            except queue.Full:
                continue
        return False

    def _pump_wait(self, session: _Session, delay: float) -> bool:
        """Wait ``delay`` seconds for the next frame's turn; True when the session was cancelled."""
        return session.cancelled.wait(delay)

    def _pump(self, session: _Session) -> None:
        clock = self._clock
        stats = session.stats
        # Wait for a small prebuffer so playback starts without crackling.
        while (
            session.buffer.qsize() < PREBUFFER_FRAMES
            and session.returncode is None
            and not session.cancelled.is_set()
            and not session.abort_reason
        ):
            time.sleep(0.01)
        timeline = _PumpTimeline()
        last_data = clock()
        underrun_since: Optional[float] = None

        def restart_timeline(reason: str) -> None:
            if timeline.anchored:
                stats.note_reset(reason)
            timeline.reset()
            stats.break_gap()

        while not session.cancelled.is_set():
            if session.abort_reason:
                self._end_aborted(session)
                return
            if not self._run_event.is_set():
                self._close_sink()
                restart_timeline("pause")
                while not self._run_event.wait(0.1):
                    if session.cancelled.is_set():
                        return
                last_data = clock()
                continue
            depth = session.buffer.qsize()
            waited_from = clock()
            try:
                frame = session.buffer.get(timeout=0.1)
            except queue.Empty:
                stats.note_wait(clock() - waited_from)
                restart_timeline("empty buffer")
                if underrun_since is None and session.returncode is None:
                    underrun_since = last_data
                if clock() - last_data > UNDERRUN_RELEASE_SECONDS:
                    self._close_sink()
                continue
            if frame is None:
                break
            last_data = clock()
            stats.note_get(last_data - waited_from, depth)
            if underrun_since is not None:
                self._note_underrun(session, last_data - underrun_since)
                underrun_since = None
                restart_timeline("underrun")
                self._rebuffer(session)
                last_data = clock()
            now = clock()
            delay = timeline.due(now) - now
            if delay < -LATE_FRAME_THRESHOLD_SECONDS:
                self._note_late_frame(session, -delay)
            if delay > 0:
                if self._pump_wait(session, delay):
                    return
            elif delay < -TIMELINE_RESET_LATENESS_SECONDS:
                restart_timeline("lateness")
                timeline.due(now)  # this frame starts the new timeline
            timeline.advance()
            target = volume_to_gain(self._volume, self._volume_curve)
            fade = self._fade
            if fade is not None and fade.session_id == session.id:
                target *= fade.next_multiplier()
            frame = apply_gain(frame, self._last_gain, target)
            self._last_gain = target
            if session.cancelled.is_set():
                return
            write_started = clock()
            self._write(frame)
            stats.note_write(write_started, clock(), self._sink_call_seconds)
            session.sent_frames += 1
            if not session.audio_started:
                session.audio_started = True
                self._emit("playback-restart")
        self._finish(session)

    # ------------------------------------------------------------ start watchdog

    @staticmethod
    def _stalled_start_reason(session: _Session, elapsed: float) -> str:
        """Why a playlist stream that has not produced audio yet should be given up ("" = wait).

        Only playlist streams are judged, and only until the first audio: a broadcast that played
        and then gets one refused segment is the player's business, and so is every ordinary file.
        """
        if not session.playlist or session.stream_ready or session.audio_started:
            return ""
        if session.http_denials >= PLAYLIST_DENIAL_LIMIT:
            return (
                f"the server refused the stream {session.http_denials} times before any audio"
            )
        if elapsed >= PLAYLIST_START_TIMEOUT_SECONDS:
            return f"no audio arrived {int(elapsed)} s after the start"
        return ""

    def _watch_start(self, session: _Session) -> None:
        """Runs beside a playlist stream until its first audio (or until it is stopped)."""
        started = time.monotonic()
        while not session.cancelled.wait(WATCHDOG_INTERVAL_SECONDS):
            if session.audio_started or session.stream_ready or session.abort_reason:
                return
            if not self._run_event.is_set():
                started = time.monotonic()  # a pause is not a stall
                continue
            reason = self._stalled_start_reason(session, time.monotonic() - started)
            if reason:
                self._abort_stalled(session, reason)
                return

    def _abort_stalled(self, session: _Session, reason: str) -> None:
        """Give a stream up and report it as a failed stream, once.

        Does nothing when ``session`` is not the current stream any more (stopped, replaced or
        already ended), so a late watchdog can never report an old stream.
        """
        with self._lock:
            if self._session is not session or session.abort_reason:
                return
            session.abort_reason = reason
        self._end_aborted(session)

    def _end_aborted(self, session: _Session) -> None:
        with self._lock:
            if self._session is not session:
                return
            self._session = None
        self._last_position = session.position
        reason = session.abort_reason or "stream given up"
        details = " | ".join(list(session.stderr_tail)[-4:])
        error = f"{reason}: {details}" if details else reason
        logging.warning(f"[FFmpeg] Giving up on a stream: {error}")
        self._kill(session)
        self._cancel_fade(FADE_ENDED)
        self._close_sink()
        self._notify_end_async(END_ERROR, error)

    @staticmethod
    def _note_underrun(session: _Session, stalled: float) -> None:
        session.underruns += 1
        session.underrun_seconds += stalled
        if session.underruns <= 10 or session.underruns % 10 == 0:
            logging.warning(
                f"[FFmpeg] Audio underrun #{session.underruns}: no decoded audio for "
                f"{stalled:.2f} s at {session.position:.1f} s into the track. ffmpeg was not "
                "delivering audio fast enough, usually a slow or unstable connection to the stream."
            )

    @staticmethod
    def _note_late_frame(session: _Session, lateness: float) -> None:
        session.late_frames += 1
        session.max_late = max(session.max_late, lateness)
        now = time.monotonic()
        if now - session.last_late_log >= STALL_LOG_INTERVAL_SECONDS:
            session.last_late_log = now
            logging.warning(
                f"[FFmpeg] Audio is reaching the sink late: {session.late_frames} late frames "
                f"so far (worst {session.max_late * 1000:.0f} ms) at {session.position:.1f} s into the track. "
                f"Pump: {session.stats.describe()}."
            )

    @staticmethod
    def _rebuffer(session: _Session) -> None:
        """Refill the prebuffer after an underrun before playing on."""
        deadline = time.monotonic() + REBUFFER_MAX_SECONDS
        while (
            session.buffer.qsize() < PREBUFFER_FRAMES
            and session.returncode is None
            and not session.cancelled.is_set()
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)

    def _finish(self, session: _Session) -> None:
        if session.cancelled.is_set():
            return
        if session.underruns or session.late_frames:
            logging.info(
                f"[FFmpeg] Stall summary: {session.underruns} underruns "
                f"({session.underrun_seconds:.2f} s without audio), {session.late_frames} late frames "
                f"(worst {session.max_late * 1000:.0f} ms), {self._dropped_frames} frames dropped by the sink so far. "
                f"Pump: {session.stats.describe()}."
            )
        if session.transient_notices:
            logging.info(
                f"[FFmpeg] Network notices during this stream: {session.transient_notices} "
                f"({session.reconnects} reconnects announced by ffmpeg); see the next line if it "
                "ended with an error."
            )
        with self._lock:
            if self._session is not session:
                return
            self._last_position = session.position
            self._session = None
        self._cancel_fade(FADE_ENDED)
        self._close_sink()
        reason = END_EOF if session.returncode == 0 else END_ERROR
        error = ""
        if reason == END_ERROR:
            error = " | ".join(list(session.stderr_tail)[-4:])
            logging.warning(
                f"[FFmpeg] Playback ended with an error (exit code {session.returncode}): {error}"
            )
        if self._on_end:
            try:
                self._on_end(reason, error)
            except Exception:
                logging.error("[FFmpeg] end callback failed", exc_info=True)

    # ------------------------------------------------------------------- sink

    def _write(self, frame: bytes) -> None:
        with self._sink_lock:
            call_started = self._clock()
            try:
                ok = self._sink.write(frame, SAMPLE_RATE, CHANNELS)
                if not ok and not self._sink_failing:
                    time.sleep(0.005)  # one quick retry, e.g. a momentarily full queue
                    ok = self._sink.write(frame, SAMPLE_RATE, CHANNELS)
            except Exception:
                self._sink_exceptions += 1
                if self._sink_exceptions == 1:
                    logging.error("[FFmpeg] audio sink failed (further errors are counted, not logged)", exc_info=True)
                ok = False
            self._sink_call_seconds = self._clock() - call_started
            if ok:
                self._sink_open = True
                self._sink_failing = False
                return
            self._sink_failing = True
            self._dropped_frames += 1
            now = time.monotonic()
            if now - self._sink_last_warning > 30:
                self._sink_last_warning = now
                logging.warning(
                    "[FFmpeg] The audio sink refused audio (not connected to a channel "
                    f"or no permission to transmit voice?). Audio is being dropped ({self._dropped_frames} frames so far)."
                )

    def _close_sink(self) -> None:
        with self._sink_lock:
            if not self._sink_open:
                return
            self._sink_open = False
            try:
                self._sink.end()
            except Exception:
                logging.error("[FFmpeg] closing the audio sink failed", exc_info=True)
