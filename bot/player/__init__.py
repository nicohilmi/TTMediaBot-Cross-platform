from __future__ import annotations
import html
import logging
import time
import threading
from typing import Any, Dict, Callable, List, Optional, TYPE_CHECKING
import functools
import random

from bot import errors, ffmpeg_locator
from bot.player.enums import Mode, State, TrackType
from bot.player.ffmpeg_engine import (
    AudioSink,
    END_EOF,
    END_ERROR,
    FADE_SUPERSEDED,
    FFmpegEngine,
)
from bot.player.autoplay_gate import AUTOPLAY_REFILL_THRESHOLD, AutoplayGate
from bot.player.track import Track
from bot.player.playback_worker import PlaybackRequestWorker
from bot.player.queue_manager import QueueManager


if TYPE_CHECKING:
    from bot import Bot


PREFETCH_DELAY_SECONDS = 0.05
# At most this many recommended songs are added by one autoplay fetch.
AUTOPLAY_MAX_TRACKS_PER_FETCH = 15
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/111.0.0.0 Safari/537.36"
)
# After a stream error, a refreshed stream resumes where playback stopped, but
# only when at least this many seconds had been played.
RESUME_AFTER_ERROR_MIN_SECONDS = 3.0


# Fail fast. The owner of the bot prefers a clear message over a silent channel: when a stream
# cannot be opened or breaks, the bot says so in the chat at once instead of retrying for minutes
# (the old schedule of 6 live retries meant up to 405 s without sound).
#
# Seconds to wait before each automatic retry of an ordinary YouTube track that failed to
# load. None: the chat is told at once and the user plays it again (``r 1``) a few seconds later,
# which is what works when YouTube refuses a fresh media URL (HTTP 403) for a moment. Put
# (2.0,) here to allow one retry for ordinary tracks as well.
STREAM_RETRY_DELAYS: tuple = ()

# A live broadcast gets ONE quick retry, to get over a connection that dropped for a moment.
# The second failure is final: the chat is told that the broadcast ended and playback stops.
# A stream that played for LIVE_STREAM_HEALTHY_SECONDS before it broke starts a new count, so a
# broadcast that is interrupted twice a day still gets its one quick retry each time.
LIVE_STREAM_RETRY_DELAYS = (1.5,)
LIVE_STREAM_HEALTHY_SECONDS = 60.0


class TeamTalkAudioSink(AudioSink):
    """Hands decoded audio to the TeamTalk client (virtual sound device).

    The TeamTalk client is created after the player, so it is looked up lazily.
    """

    def __init__(self, bot: "Bot") -> None:
        self._bot = bot

    def write(self, pcm: bytes, sample_rate: int, channels: int) -> bool:
        return self._bot.ttclient.insert_audio(pcm, sample_rate, channels)

    def end(self) -> None:
        self._bot.ttclient.end_audio_input()


class Player:
    def __init__(self, bot: Bot):
        self.bot = bot
        self.config = bot.config.player
        self.cache = bot.cache
        self.cache_manager = bot.cache_manager
        ffmpeg_path = ffmpeg_locator.get_ffmpeg(self.config.ffmpeg_path)
        self._default_user_agent = DEFAULT_USER_AGENT
        self._engine = FFmpegEngine(
            ffmpeg_path,
            TeamTalkAudioSink(bot),
            buffer_seconds=self.config.buffer_seconds,
            network_timeout=self.config.network_timeout,
            volume_curve=self.config.volume_curve,
            on_end=self.on_end_file,
            on_event=self._on_engine_event,
            on_metadata=self.on_metadata_update,
        )
        self._engine.volume = self.config.default_volume
        self._refresh_in_progress = False
        # Bumped by every playback start so a delayed stream retry can tell that the
        # user has moved on and must not restart the old track.
        self._play_token = 0
        # The track the user asked for by name or link (not one that follows it).
        self._requested_track: Optional[Track] = None
        # True while stop() is fading the volume out. A second stop() then cuts
        # the fade short, and a track that ends meanwhile does not start the next.
        self._fading_out = False
        self.track_list: List[Track] = []
        self.track: Track = Track()
        self.track_index: int = -1
        self.state = State.Stopped
        self.mode = Mode.TrackList
        self.volume = self.config.default_volume
        self.is_playlist: bool = False
        self._navigation_lock = threading.RLock()
        self._playback_trace_lock = threading.Lock()
        self._playback_trace_counter = 0
        self._playback_trace: Dict[str, Any] = {}
        self._pending_playback_context: Dict[str, Any] = {}
        self._prefetch_lock = threading.Lock()
        self._prefetch_timer_lock = threading.Lock()
        self._prefetch_timer: Optional[threading.Timer] = None
        # Identity of the playback session: bumped whenever a new request replaces the track list
        # (play with tracks, a track taken from the queue, stop). Work that was started for an
        # older session (an autoplay fetch) carries the number it was made under and is dropped
        # when it no longer matches. next / previous / refresh stay inside one session.
        self._session_generation = 0
        # Guards the track list and the generation: short critical sections, never held across
        # network work (resolving a track), so neither stop() nor a merge waits for a resolve.
        self._track_list_lock = threading.RLock()
        # True once the current stream produced its first audio (the engine's playback-restart).
        self._audio_started = False
        # Newest playback request (see playback_worker): a request that is not the newest one when
        # it is ready is dropped. Separate from _play_token, which counts started streams.
        self._request_lock = threading.RLock()
        self._request_generation = 0
        self.playback_worker = PlaybackRequestWorker(self)

        self.queue: QueueManager = QueueManager()
        # One gate for every autoplay fetch (see bot/player/autoplay_gate.py).
        self.autoplay_gate = AutoplayGate(self.autoplay_needed)

    def initialize(self) -> None:
        logging.debug("Initializing player")
        logging.debug("Player initialized")

    def run(self) -> None:
        logging.debug("Player is ready (FFmpeg engine)")

    def close(self) -> None:
        logging.debug("Closing player")
        self._cancel_prefetch()
        self.autoplay_gate.cancel()
        self.close_playback_worker()
        if self.state != State.Stopped:
            self.stop()
        self._engine.close()
        logging.debug("Player closed")

    def play(
        self,
        tracks: Optional[List[Track]] = None,
        start_track_index: Optional[int] = None,
        is_playlist: Optional[bool] = None,
        timing_context: Optional[Dict[str, Any]] = None,
    ) -> None:
        if tracks is not None:
            # A direct play is the newest request: a ``p`` request still being resolved is stale now.
            self.invalidate_playback_requests()
            self._start_tracks(tracks, start_track_index, is_playlist, timing_context)
        else:
            self._engine.resume()
        self._engine.volume = self.volume
        self.state = State.Playing

    def _start_tracks(
        self,
        tracks: List[Track],
        start_track_index: Optional[int],
        is_playlist: Optional[bool],
        timing_context: Optional[Dict[str, Any]],
    ) -> None:
        # ``start_track_index`` None means "not given"; 0 is the first track.
        with self._track_list_lock:
            if start_track_index is not None:
                # An index outside the list raises IndexError before anything is changed.
                chosen = tracks[start_track_index]
                new_index = (
                    start_track_index
                    if start_track_index >= 0
                    else len(tracks) + start_track_index
                )
                shuffle_now = False
            elif self.mode == Mode.Random:
                if not tracks:
                    raise IndexError("the track list is empty")
                chosen, new_index, shuffle_now = None, 0, True
            else:
                chosen = tracks[0]
                new_index = 0
                shuffle_now = False
            self.track_list = tracks
            self.is_playlist = is_playlist if is_playlist is not None else len(tracks) > 1
            if shuffle_now:
                self.shuffle(True)
                new_index = self._index_list[0]
                chosen = tracks[new_index]
            self.track_index = new_index
            self.track = chosen
            self._begin_session()
            track = self.track
        self._pending_playback_context = timing_context or {}
        self._requested_track = track
        self._play(track.url)

    # ------------------------------------------------------- asynchronous playback requests
    def new_playback_request_id(self) -> int:
        """Register a new playback request: it is the newest from now on, older ones are stale."""
        with self._request_lock:
            self._request_generation += 1
            return self._request_generation

    def invalidate_playback_requests(self) -> None:
        """Whatever request is still being resolved will not be played (a direct play or a stop
        happened after it)."""
        with self._request_lock:
            self._request_generation += 1

    def is_current_playback_request(self, request_id: int) -> bool:
        return request_id == self._request_generation

    def commit_playback_request(
        self,
        request_id: int,
        tracks: List[Track],
        timing_context: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Switch to ``tracks`` if ``request_id`` is still the newest request. Returns False,
        having changed nothing, when it is not. The links must be resolved already: nothing slow
        runs while the lock is held, and the old song plays until the new stream replaces it."""
        with self._request_lock:
            if request_id != self._request_generation:
                return False
            self._start_tracks(tracks, None, None, timing_context)
            self._engine.volume = self.volume
            self.state = State.Playing
            return True

    def close_playback_worker(self) -> None:
        worker = getattr(self, "playback_worker", None)
        if worker is not None:
            worker.close()
            self.invalidate_playback_requests()

    def _begin_session(self) -> None:
        """A new playback request replaced the list: whatever was asked for the old one is stale.
        The caller holds ``_track_list_lock``."""
        self._session_generation += 1
        self.autoplay_gate.cancel()

    def autoplay_generation(self) -> int:
        """The number of the playback session that is current now (see ``_session_generation``)."""
        return self._session_generation

    def pause(self) -> None:
        self.state = State.Paused
        self._engine.pause()

    def stop(self, fade: float = 0.0) -> None:
        """Stop playback.

        With ``fade`` > 0 and a track playing, the volume first falls to silence
        over that many seconds (the volume setting itself is not changed). A
        second ``stop`` during the fade stops at once, and starting other
        playback during the fade cancels the stop.
        """
        if fade > 0 and not self._fading_out and self.state == State.Playing:
            self._fading_out = True
            try:
                self._cancel_prefetch()
                outcome = self._engine.fade_out_and_stop(fade)
            finally:
                self._fading_out = False
            if outcome == FADE_SUPERSEDED:
                return
        self.invalidate_playback_requests()
        self._cancel_prefetch()
        self.state = State.Stopped
        self._engine.stop()
        with self._track_list_lock:
            self.track_list = []
            self.track = Track()
            self.track_index = -1
            self.is_playlist = False
            self._begin_session()

    def _play(
        self,
        arg: str,
        save_to_recents: bool = True,
        start_position: float = 0.0,
        is_refresh: bool = False,
    ) -> None:
        trace = self._start_playback_trace()
        self._refresh_in_progress = is_refresh
        self._audio_started = False
        if not is_refresh:
            self._play_token = getattr(self, "_play_token", 0) + 1
        if save_to_recents:
            try:
                if 0 <= self.track_index < len(self.track_list):
                    track_raw = self.track_list[self.track_index].get_raw()
                    if not self.cache.recents or self.cache.recents[-1] != track_raw:
                        self.cache.recents.append(track_raw)
                        self.cache_manager.save()
            except Exception as e:
                logging.debug(f"[Player] Failed to save recents: {e}")

        # Per-track HTTP headers (e.g. from yt-dlp); the User-Agent
        # is passed separately because FFmpeg has a dedicated option for it.
        extra_info = getattr(self.track, "extra_info", None) or {}
        headers = extra_info.get("http_headers", {}) or {}
        user_agent = headers.get("User-Agent") or self._default_user_agent
        other_headers = {
            key: value for key, value in headers.items() if key.lower() != "user-agent"
        }
        # A broadcast from yt-dlp is an HLS playlist and says so (format "hls"); the
        # engine then adds the HLS-only ffmpeg options. Everything else is judged by its link.
        play_options: Dict[str, Any] = {}
        if (
            getattr(self.track, "type", None) == TrackType.Live
            and str(extra_info.get("format", "")).lower() == "hls"
        ):
            play_options["hls"] = True
        self._engine.play(
            arg,
            start=start_position,
            headers=other_headers,
            user_agent=user_agent,
            **play_options,
        )
        self._log_playback_timing("ffmpeg_play_submitted", trace)
        # No prefetch and no autoplay here: both start from the engine's playback-restart event,
        # once this stream really produces audio (see _on_engine_event).

    def _schedule_prefetch(self) -> None:
        with self._prefetch_timer_lock:
            if self._prefetch_timer is not None:
                self._prefetch_timer.cancel()
            timer = threading.Timer(
                PREFETCH_DELAY_SECONDS,
                self._prefetch_next_track,
            )
            timer.daemon = True
            self._prefetch_timer = timer
            timer.start()

    def _cancel_prefetch(self) -> None:
        with self._prefetch_timer_lock:
            if self._prefetch_timer is not None:
                self._prefetch_timer.cancel()
                self._prefetch_timer = None

    def _start_playback_trace(self) -> Dict[str, Any]:
        with self._playback_trace_lock:
            self._playback_trace_counter += 1
            timing_context = self._pending_playback_context
            self._pending_playback_context = {}
            trace = {
                "id": self._playback_trace_counter,
                "started_at": time.perf_counter(),
                "track": self.track.name or "Unknown",
                "service": self.track.service or "unknown",
                "timing_context": timing_context,
                "summary_logged": False,
            }
            self._playback_trace = trace
        self._log_playback_timing("player_play_started", trace)
        return trace

    def _log_playback_timing(
        self, stage: str, trace: Optional[Dict[str, Any]] = None
    ) -> None:
        current_trace = trace or self._playback_trace
        if not current_trace:
            return
        elapsed_ms = (
            time.perf_counter() - current_trace["started_at"]
        ) * 1000
        logging.info(
            "[PlaybackTiming] "
            f"trace={current_trace['id']} "
            f"stage={stage} "
            f"elapsed_ms={elapsed_ms:.2f} "
            f"service={current_trace['service']} "
            f"track={current_trace['track']!r}"
        )
        if stage == "playback-restart":
            self._log_playback_total(current_trace)

    def _log_playback_total(self, trace: Dict[str, Any]) -> None:
        context = trace["timing_context"]
        if not context or trace["summary_logged"]:
            return
        trace["summary_logged"] = True
        total_ms = (time.perf_counter() - context["started_at"]) * 1000
        kind = context["kind"]
        details = f"query={context['query']!r} " if kind == "search" else ""
        logging.info(
            f"[PlaybackTiming] {kind}_to_playback_completed "
            f"total_ms={total_ms:.2f} {details}"
            f"service={trace['service']} track={trace['track']!r}"
        )

    def _on_engine_event(self, event_name: str) -> None:
        self._log_playback_timing(event_name)
        if event_name == "playback-restart":
            if self._refresh_in_progress:
                # Keep the "already refreshed" mark so a stream that keeps
                # failing is not refreshed forever.
                self._refresh_in_progress = False
            else:
                self.track._stream_refresh_attempted = False
            # The main track is audible now: only from here the next track is prefetched and
            # the autoplay list is refilled, so neither competes with its first seconds.
            self._audio_started = True
            self._check_and_trigger_autoplay()
            self._schedule_prefetch()

    def _sync_index_list(self) -> None:
        if self.mode == Mode.Random:
            if not hasattr(self, "_index_list") or not self._index_list:
                self.shuffle(True, preserve_current=True)
            elif len(self._index_list) < len(self.track_list):
                existing = set(self._index_list)
                missing = [i for i in range(len(self.track_list)) if i not in existing]
                random.shuffle(missing)
                self._index_list.extend(missing)

    def _prefetch_next_track(self) -> None:
        if not self._prefetch_lock.acquire(blocking=False):
            logging.info("[PlaybackTiming] next_track_prefetch_skipped reason=already_running")
            return
        started_at = time.perf_counter()
        try:
            if not getattr(self, "_audio_started", True):
                logging.info("[PlaybackTiming] next_track_prefetch_skipped reason=audio_not_started")
                return
            # Se há faixa na fila, ela será a próxima — prefetch dela
            next_from_queue = self.queue.peek_next()
            if next_from_queue is not None:
                if not next_from_queue._is_fetched:
                    logging.info(f"Prefetching next track from queue: {next_from_queue.name}")
                    _ = next_from_queue.url
                    elapsed_ms = (time.perf_counter() - started_at) * 1000
                    logging.info(
                        "[PlaybackTiming] next_track_prefetch_completed "
                        f"elapsed_ms={elapsed_ms:.2f} source=queue "
                        f"service={next_from_queue.service} "
                        f"track={next_from_queue.name!r}"
                    )
                return

            if not self.track_list:
                return

            next_index = -1
            if self.mode == Mode.Random:
                self._sync_index_list()
                try:
                    current_pos = self._index_list.index(self.track_index)
                    if current_pos + 1 < len(self._index_list):
                        next_index = self._index_list[current_pos + 1]
                    elif len(self._index_list) > 0:
                        next_index = self._index_list[0]
                except (ValueError, IndexError, AttributeError):
                    pass
            elif self.mode == Mode.RepeatTrack:
                next_index = self.track_index
            else:
                if self.track_index + 1 < len(self.track_list):
                    next_index = self.track_index + 1
                elif self.mode == Mode.RepeatTrackList and len(self.track_list) > 0:
                    next_index = 0

            if next_index != -1 and next_index < len(self.track_list):
                next_track = self.track_list[next_index]
                if not next_track._is_fetched:
                    logging.info(f"Prefetching next track: {next_track.name}")
                    _ = next_track.url
                    elapsed_ms = (time.perf_counter() - started_at) * 1000
                    logging.info(
                        "[PlaybackTiming] next_track_prefetch_completed "
                        f"elapsed_ms={elapsed_ms:.2f} source=track_list "
                        f"service={next_track.service} track={next_track.name!r}"
                    )
        except Exception as e:
            elapsed_ms = (time.perf_counter() - started_at) * 1000
            logging.warning(
                "[PlaybackTiming] next_track_prefetch_failed "
                f"elapsed_ms={elapsed_ms:.2f} error={e!r}"
            )
        finally:
            self._prefetch_lock.release()

    def play_from_queue(self, started_at: Optional[float] = None) -> bool:
        started_at = started_at or time.perf_counter()
        next_track = self.queue.pop_next()
        if next_track is None:
            return False

        logging.info(f"Playing from queue: {next_track.name}")
        with self._track_list_lock:
            self.track_list = [next_track]
            self.track_index = 0
            self.track = next_track
            self._begin_session()
        self._set_next_playback_context(started_at)
        self._play(next_track.url)
        self.state = State.Playing
        self._log_next_track_completed(started_at, "queue")
        return True

    def _get_track_video_id(self, track: Optional[Track]) -> Optional[str]:
        if not track:
            return None
        info = getattr(track, "extra_info", None) or {}
        vid = info.get("videoId") or info.get("id") or info.get("contentId")
        if vid:
            return str(vid)
        url = getattr(track, "_url", "")
        if url:
            if "v=" in url:
                return url.split("v=")[1].split("&")[0].split("?")[0]
            elif "youtu.be" in url:
                return url.split("/")[-1].split("?")[0]
        return None

    @staticmethod
    def _is_live_track(track: Optional[Track]) -> bool:
        """A live broadcast of any service: it has no "next song" to be recommended after."""
        if track is None:
            return False
        if getattr(track, "type", None) == TrackType.Live:
            return True
        return bool((getattr(track, "extra_info", None) or {}).get("is_live"))

    def _autoplay_blocked_reason(self) -> str:
        """Why recommendations must not be added to the current list now ("" when they may).

        Autoplay only completes a list of ONE requested song. It never applies to an explicit
        playlist, to the single / repeat-one modes, or to a live broadcast.
        """
        if not self.track_list:
            return "empty_list"
        if self.mode == Mode.SingleTrack:
            return "single_track_mode"
        if self.mode == Mode.RepeatTrack:
            return "repeat_track_mode"
        if self.is_playlist:
            return "playlist"
        if self._is_live_track(self.track):
            return "live"
        return ""

    def autoplay_needed(self) -> bool:
        """True when a recommendation fetch would help: autoplay applies to this list and few
        songs are left after the current one. Also asked again just before a fetch runs."""
        if self._autoplay_blocked_reason():
            return False
        return len(self.track_list) - 1 - self.track_index <= AUTOPLAY_REFILL_THRESHOLD

    def _check_and_trigger_autoplay(self) -> None:
        """Ask for more autoplay songs when few are left.

        Never fetches by itself: the request goes through ``autoplay_gate``, which turns a burst of
        requests (skipping n, n, n) into a single fetch for the last track, runs it on its own
        thread, and drops it when the list has been refilled meanwhile. Without it every skip
        started a fetch for another video and the list grew from 16 to 76 songs.

        The request is made for the playback session that is current now; its result is merged
        only while that session is still the current one (see ``add_autoplay_tracks``).
        """
        try:
            if not self.autoplay_needed():
                return
            generation = self.autoplay_generation()
            candidates = []
            if self.track:
                candidates.append(self.track)
            for t in reversed(self.track_list):
                if t not in candidates:
                    candidates.append(t)

            for cand in candidates:
                target_id = self._get_track_video_id(cand)
                if target_id:
                    service_name = getattr(cand, "service", None) or self.bot.service_manager.service.name
                    service = self.bot.service_manager.get_service_by_name(service_name)
                    fetch = getattr(service, "_fetch_autoplay_sync", None)
                    if fetch is not None:
                        self.autoplay_gate.request(
                            functools.partial(fetch, generation=generation), target_id
                        )
                        break
        except Exception as e:
            logging.debug(f"[Player] Autoplay check trigger error: {e}")

    def add_autoplay_tracks(
        self, tracks: List[Track], trigger_video_id: str, generation: int
    ) -> int:
        """Add recommended ``tracks`` to the list, atomically. Returns how many were added.

        The only place where recommendations enter the track list. Services fetch them (slow,
        no lock held) and hand them over here; everything that decides whether they still belong
        is checked under one lock, at the moment of the merge:

        * the playback session is the one the request was made for (``generation``);
        * autoplay still applies (mode, not a playlist, not a live broadcast);
        * the video that triggered the request is still part of the list;
        * the list still needs songs (it may have been refilled meanwhile);
        * a song already in the list (or just played) is not added again.

        A result that fails a check is dropped whole and logged.
        """
        with self._track_list_lock:
            if generation != self._session_generation:
                return self._autoplay_discarded("stale_session", trigger_video_id, len(tracks))
            reason = self._autoplay_blocked_reason()
            if reason:
                return self._autoplay_discarded(reason, trigger_video_id, len(tracks))
            list_ids = {self._get_track_video_id(t) for t in self.track_list}
            if str(trigger_video_id) not in list_ids:
                return self._autoplay_discarded("trigger_not_in_list", trigger_video_id, len(tracks))
            if not self.autoplay_needed():
                return self._autoplay_discarded("list_not_empty_enough", trigger_video_id, len(tracks))
            first_recent = max(0, self.track_index - 15)
            known = {
                self._get_track_video_id(t) for t in self.track_list[first_recent:]
            }
            known.add(str(trigger_video_id))
            known.discard(None)
            added: List[Track] = []
            for candidate in tracks:
                candidate_id = self._get_track_video_id(candidate)
                if not candidate_id or candidate_id in known:
                    continue
                known.add(candidate_id)
                added.append(candidate)
                if len(added) >= AUTOPLAY_MAX_TRACKS_PER_FETCH:
                    break
            if not added:
                logging.info(
                    f"[Autoplay] autoplay_merge_empty trigger={trigger_video_id} "
                    f"offered={len(tracks)} reason=no_new_unique_tracks"
                )
                return 0
            had_next = self.track_index + 1 < len(self.track_list)
            self.track_list.extend(added)
            total = len(self.track_list)
            audible = self._audio_started
        logging.info(
            f"[Autoplay] autoplay_merged trigger={trigger_video_id} added={len(added)} total={total}"
        )
        if audible and not had_next:
            # The song that is playing had no next one; now it has. This is not a prefetch
            # started by the merge before audio: the main track is already audible.
            self._schedule_prefetch()
        return len(added)

    @staticmethod
    def _autoplay_discarded(reason: str, trigger_video_id: str, offered: int) -> int:
        logging.info(
            f"[Autoplay] autoplay_merge_discarded reason={reason} "
            f"trigger={trigger_video_id} offered={offered}"
        )
        return 0

    def _replenish_autoplay_sync(self) -> bool:
        try:
            if self._autoplay_blocked_reason():
                return False
            generation = self.autoplay_generation()
            candidates = []
            if self.track:
                candidates.append(self.track)
            for t in reversed(self.track_list):
                if t not in candidates:
                    candidates.append(t)

            for cand in candidates:
                target_id = self._get_track_video_id(cand)
                if target_id:
                    service_name = getattr(cand, "service", None) or self.bot.service_manager.service.name
                    service = self.bot.service_manager.get_service_by_name(service_name)
                    if hasattr(service, "_fetch_autoplay_sync"):
                        if service._fetch_autoplay_sync(target_id, generation=generation):
                            return True
        except Exception as e:
            logging.warning(f"[Player] Sync autoplay replenishment error: {e}")
        return False

    def next(self) -> None:
        with self._navigation_lock:
            self._next_locked()

    def _next_locked(self) -> None:
        started_at = time.perf_counter()
        previous_track = self.track.name or "Unknown"
        logging.info(
            "[PlaybackTiming] next_track_started "
            f"previous_track={previous_track!r} queue_size={self.queue.size}"
        )
        if not self.queue.is_empty:
            if self.play_from_queue(started_at):
                return

        track_index = self.track_index
        if len(self.track_list) > 0:
            if self.mode == Mode.Random:
                self._sync_index_list()
                try:
                    current_position = self._index_list.index(self.track_index)
                    if current_position + 1 < len(self._index_list):
                        track_index = self._index_list[current_position + 1]
                    else:
                        if self.is_playlist and self.mode != Mode.RepeatTrackList:
                            raise errors.NoNextTrackError()
                        self.shuffle(True)
                        track_index = self._index_list[0] if self._index_list else 0
                except (IndexError, ValueError, AttributeError):
                    if self.is_playlist and self.mode != Mode.RepeatTrackList:
                        raise errors.NoNextTrackError()
                    self.shuffle(True)
                    track_index = self._index_list[0] if self._index_list else 0
            else:
                track_index += 1
        else:
            track_index = 0

        if track_index >= len(self.track_list):
            if self.mode == Mode.RepeatTrackList:
                self._set_next_playback_context(started_at)
                self.play_by_index(0)
                self._log_next_track_completed(started_at, "repeat_track_list")
                return
            if not self.is_playlist:
                self._replenish_autoplay_sync()
            if track_index >= len(self.track_list):
                raise errors.NoNextTrackError()

        try:
            self._set_next_playback_context(started_at)
            self.play_by_index(track_index)
            self._log_next_track_completed(started_at, "track_list")
        except errors.IncorrectTrackIndexError:
            if self.mode == Mode.RepeatTrackList:
                self._set_next_playback_context(started_at)
                self.play_by_index(0)
                self._log_next_track_completed(started_at, "repeat_track_list")
            elif self.mode == Mode.Random and not self.is_playlist:
                self.shuffle(True)
                self._set_next_playback_context(started_at)
                self.play_by_index(self._index_list[0] if self._index_list else 0)
                self._log_next_track_completed(started_at, "random")
            else:
                raise errors.NoNextTrackError()

    def _set_next_playback_context(self, started_at: float) -> None:
        self._pending_playback_context = {
            "kind": "next_track",
            "started_at": started_at,
        }

    def _log_next_track_completed(self, started_at: float, source: str) -> None:
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        logging.info(
            "[PlaybackTiming] next_track_submitted "
            f"elapsed_ms={elapsed_ms:.2f} source={source} "
            f"service={self.track.service} track={self.track.name!r}"
        )

    def previous(self) -> None:
        # Serialised with next(): both change track_index, and they run on different threads
        # (the command thread and the engine's end-of-track callback).
        with self._navigation_lock:
            self._previous_locked()

    def _previous_locked(self) -> None:
        """The body of previous(); the caller holds ``_navigation_lock``.

        Mode.RepeatTrack only decides what happens when a track ENDS by itself (it is played
        again). A manual previous (and next) still moves to the neighbouring track, so in that
        mode ``previous`` on the first track raises NoPreviousTrackError like in the normal mode;
        Mode.RepeatTrackList wraps around to the last track instead.
        """
        track_index = self.track_index
        if len(self.track_list) > 0:
            if self.mode == Mode.Random:
                self._sync_index_list()
                try:
                    current_position = self._index_list.index(self.track_index)
                    if current_position > 0:
                        track_index = self._index_list[current_position - 1]
                    else:
                        track_index = self._index_list[-1]
                except (IndexError, ValueError, AttributeError):
                    track_index = self.track_index
            else:
                if track_index == 0 and self.mode != Mode.RepeatTrackList:
                    raise errors.NoPreviousTrackError
                else:
                    track_index -= 1
        else:
            track_index = 0
        try:
            self.play_by_index(track_index)
        except errors.IncorrectTrackIndexError:
            if self.mode == Mode.RepeatTrackList:
                self.play_by_index(len(self.track_list) - 1)
            else:
                raise errors.NoPreviousTrackError

    def play_by_index(self, index: int) -> None:
        if index < len(self.track_list) and index >= (0 - len(self.track_list)):
            self.track = self.track_list[index]
            self.track_index = index if index >= 0 else len(self.track_list) + index
            try:
                self._play(self.track.url)
                self.state = State.Playing
            except errors.ServiceError as e:
                logging.warning(f"[Player] Track '{self.track.name}' is unplayable ({e}). Auto-skipping to next track...")
                if self.mode != Mode.SingleTrack and len(self.track_list) > index + 1:
                    self.next()
                else:
                    raise
        else:
            raise errors.IncorrectTrackIndexError()

    def set_volume(self, volume: int) -> None:
        volume = volume if volume <= self.config.max_volume else self.config.max_volume
        self.volume = volume
        if self.config.volume_fading:
            current = int(self._engine.volume)
            n = 1 if current < volume else -1
            for i in range(current, volume, n):
                self._engine.volume = i
                time.sleep(self.config.volume_fading_interval)
        self._engine.volume = volume

    def _is_seekable_source(self) -> bool:
        """Streams whose length FFmpeg cannot report are only seeked when the
        track is known not to be a live stream."""
        return self.track.type not in (TrackType.Live, TrackType.Direct)

    def get_speed(self) -> float:
        return self._engine.speed

    def set_speed(self, arg: float) -> None:
        if arg < 0.25 or arg > 4:
            raise ValueError()
        self._engine.set_speed(arg, force=self._is_seekable_source())

    def seek_back(self, step: Optional[float] = None) -> None:
        step = step if step else self.config.seek_step
        if step <= 0:
            raise ValueError()
        self._engine.seek(-step, force=self._is_seekable_source())

    def seek_forward(self, step: Optional[float] = None) -> None:
        step = step if step else self.config.seek_step
        if step <= 0:
            raise ValueError()
        self._engine.seek(step, force=self._is_seekable_source())

    def get_duration(self) -> float:
        duration = self._engine.duration
        return duration if duration is not None else 0.0

    def get_position(self) -> float:
        return self._engine.position

    def shuffle(self, enable: bool, preserve_current: bool = False) -> None:
        if enable:
            if not self.track_list:
                self._index_list = []
                return
            indices = list(range(len(self.track_list)))
            if preserve_current and self.track_index in indices:
                indices.remove(self.track_index)
                random.shuffle(indices)
                self._index_list = [self.track_index] + indices
            else:
                random.shuffle(indices)
                self._index_list = indices
            logging.info(f"[Player] Shuffled playlist of {len(self.track_list)} tracks 100% randomly (preserve_current={preserve_current}). First picked track index: {self._index_list[0] if self._index_list else None}")
        else:
            if hasattr(self, "_index_list"):
                del self._index_list

    def _parse_metadata(self, metadata: Dict[str, Any]) -> str:
        stream_names = ["icy-name"]
        stream_name = None
        title = None
        artist = None
        for i in metadata:
            if i in stream_names:
                stream_name = html.unescape(metadata[i])
            if "title" in i.lower():
                title = html.unescape(metadata[i])
            if "artist" in i.lower():
                artist = html.unescape(metadata[i])
        chunks: List[str] = []
        chunks.append(artist) if artist else ...
        chunks.append(title) if title else ...
        chunks.append(stream_name) if stream_name else ...
        return " - ".join(chunks)

    def on_end_file(self, reason: str, error: str = "") -> None:
        """Called by the FFmpeg engine (on its own thread) when a stream ends
        by itself: ``eof`` for a normal end, ``error`` when it failed."""
        live = self._is_live_stream(self.track)
        # A live stream does not end by itself: FFmpeg stops when the connection drops, when the
        # playlist link expires or when the broadcast is over, so a normal end (eof) counts too.
        if (reason == END_ERROR or (reason == END_EOF and live)) and self.track.service in ("yt", "ytm"):
            if live and not error:
                error = "the live stream stopped"
            played = self._engine.last_position if live else None
            if self._retry_failed_stream(error, played=played):
                return
            if self.state == State.Playing and not getattr(self, "_fading_out", False):
                # Out of retries. Never move on silently: the chat already said
                # the requested song is playing.
                if not self._give_up_on_stream(self.track, error):
                    return
        if self.state == State.Playing and self._engine.idle and not self._fading_out:
            self._advance_after_track_end()

    def _advance_after_track_end(self) -> None:
        if self.mode == Mode.SingleTrack or self.track.type == TrackType.Direct:
            # Mesmo em SingleTrack/Direct, a fila tem prioridade
            if not self.queue.is_empty:
                self.play_from_queue()
            else:
                self.stop()
        elif self.mode == Mode.RepeatTrack:
            # RepeatTrack repete a atual — fila NÃO interrompe automaticamente
            # O usuário pode usar 'qs' para pular para a fila manualmente
            self.play_by_index(self.track_index)
        else:
            # Para todos os outros modos, a fila tem prioridade
            if not self.queue.is_empty:
                self.play_from_queue()
            else:
                try:
                    self.next()
                except errors.NoNextTrackError:
                    self.stop()

    @staticmethod
    def _is_live_stream(track: Track) -> bool:
        return track.type == TrackType.Live and track.service in ("yt", "ytm")

    def _retry_failed_stream(self, error: str, played: Optional[float] = None) -> bool:
        """Schedule the next retry of a failed YouTube stream.

        ``played`` is how many seconds the stream played before it stopped (only given when the
        engine reported the stop). A live stream that played for a while before stopping starts
        a new count, so a broadcast that is interrupted twice a day is never given up; one that
        keeps failing right away is, after the last delay.

        Returns True when a retry was started or scheduled, False when playback
        was stopped meanwhile or every retry has been used.
        """
        track = self.track
        if self.state != State.Playing or getattr(self, "_fading_out", False):
            return False
        live = self._is_live_stream(track)
        delays = LIVE_STREAM_RETRY_DELAYS if live else STREAM_RETRY_DELAYS
        done = getattr(track, "_stream_retry_count", None)
        if done is None:
            done = 1 if getattr(track, "_stream_refresh_attempted", False) else 0
        if live and played is not None and played >= LIVE_STREAM_HEALTHY_SECONDS:
            done = 0
        if done >= len(delays):
            return False
        delay = delays[done]
        track._stream_refresh_attempted = True
        track._stream_retry_count = done + 1
        # A live stream has no position to return to: it goes on where the broadcast is now.
        resume_at = 0.0 if live else self._engine.last_position
        if resume_at < RESUME_AFTER_ERROR_MIN_SECONDS:
            resume_at = 0.0
        logging.warning(
            "[PlaybackTiming] youtube_stream_refresh_started "
            f"track={track.name!r} attempt={done + 1}/{len(delays)} "
            f"delay={delay:.1f}s error={error[:200]!r}"
        )
        token = getattr(self, "_play_token", 0)
        # Always on a thread of its own, even with no delay: this method is reached from the
        # FFmpegPump thread, and refresh_stream() asks yt-dlp, which can take several
        # seconds. A Timer is a thread, so a delay of 0 starts one at once.
        timer = threading.Timer(
            max(delay, 0.0), self._run_stream_retry, args=(track, resume_at, token)
        )
        timer.daemon = True
        timer.name = "StreamRetry"
        timer.start()
        return True

    def _stream_retry_is_current(self, track: Track, token: int) -> bool:
        return (
            self.track is track
            and token == getattr(self, "_play_token", 0)
            and self.state == State.Playing
        )

    def _run_stream_retry(self, track: Track, resume_at: float, token: int) -> None:
        """Fetch a fresh link and play it again. Runs on a worker thread, never on FFmpegPump.

        The yt-dlp call can take a long time, so the user may have played, stopped or skipped
        meanwhile: the track and play token are checked again before anything is done with the
        result. A failure is final (no further automatic attempt): the chat is told and playback
        stops (or, for a song that follows another one, moves on).
        """
        if not self._stream_retry_is_current(track, token):
            logging.debug("[Player] stream retry dropped: playback changed meanwhile")
            return
        was_live = self._is_live_stream(track)
        try:
            refreshed_url = track.refresh_stream()
            if not self._stream_retry_is_current(track, token):
                logging.debug("[Player] stream retry dropped: playback changed during the refresh")
                return
            if was_live and track.type != TrackType.Live:
                # The link now leads to the recording of the broadcast: it is over.
                logging.info(f"[Player] live stream ended: {track.name!r}")
                self._notify_live_ended(track)
                self.stop()
                return
            self._play(
                refreshed_url,
                save_to_recents=False,
                start_position=resume_at,
                is_refresh=True,
            )
        except Exception as refresh_error:
            logging.error(
                "[PlaybackTiming] youtube_stream_refresh_failed "
                f"track={track.name!r} error={refresh_error!r}"
            )
            if not self._stream_retry_is_current(track, token):
                return
            if self._give_up_on_stream(track, str(refresh_error)):
                self._advance_after_track_end()

    def _give_up_on_stream(self, track: Track, error: str) -> bool:
        """Report a track or broadcast that could not be played (or played on).

        Returns True when the caller should go on to the next track, False when
        playback was stopped. A live broadcast always ends in a message and a clean
        stop(). The track the user asked for is never replaced by another song behind
        their back.
        """
        explicit = track is getattr(self, "_requested_track", None)
        live = self._is_live_stream(track)
        logging.error(
            "[PlaybackTiming] youtube_stream_unplayable "
            f"track={track.name!r} attempts={getattr(track, '_stream_retry_count', 0)} "
            f"requested_by_user={explicit} live={live} error={error[:200]!r}"
        )
        if live:
            self._notify_live_ended(track)
            self.stop()
            return False
        self._notify_unplayable(track, skipping=not explicit)
        if explicit:
            self.stop()
            return False
        return True

    def _notify_live_ended(self, track: Track) -> None:
        try:
            text = self.bot.translator.translate('The live stream "{name}" has ended.')
            self.bot.ttclient.send_message(text.format(name=track.name), type=2)
        except Exception:
            logging.debug("[Player] could not announce the end of the live stream", exc_info=True)

    def _notify_unplayable(self, track: Track, skipping: bool) -> None:
        try:
            translate = self.bot.translator.translate
            if skipping:
                text = translate(
                    'Could not play "{name}": the audio stream could not be loaded. Skipping to the next track.'
                )
            else:
                text = translate(
                    'Could not play "{name}": the audio stream could not be loaded. Please try again in a moment.'
                )
            self.bot.ttclient.send_message(text.format(name=track.name), type=2)
        except Exception:
            logging.debug("[Player] could not announce the failed track", exc_info=True)

    def on_metadata_update(self, name: str, value: Any) -> None:
        if self._engine.idle:
            return
        if self.track.type == TrackType.Direct or self.track.type == TrackType.Local:
            metadata = self._engine.metadata
            media_title = html.unescape(self._engine.media_title)
            try:
                new_name = self._parse_metadata(metadata)
                if not new_name:
                    new_name = media_title
            except TypeError:
                new_name = media_title
            if new_name and self.track.name != new_name:
                self.track.name = new_name
