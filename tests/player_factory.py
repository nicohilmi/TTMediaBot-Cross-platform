"""A Player without its FFmpeg engine, for the tests of the list / autoplay / navigation logic."""
import threading
from types import SimpleNamespace
from unittest.mock import Mock

from bot.player import Player
from bot.player.enums import Mode, State
from bot.player.queue_manager import QueueManager
from bot.player.track import Track


def make_track(video_id, service="yt", **kwargs):
    return Track(
        service=service,
        url=f"https://www.youtube.com/watch?v={video_id}",
        name=f"Song {video_id}",
        extra_info={"videoId": video_id, "id": video_id},
        **kwargs,
    )


def make_player(count=1, index=0, mode=Mode.TrackList, is_playlist=False, gate=None):
    """A Player whose list holds ``count`` tracks with the ids s00, s01 ... and whose ``_play``
    and ``stop`` engine work is replaced by mocks."""
    player = object.__new__(Player)
    player.track_list = [make_track(f"s{i:02d}") for i in range(count)]
    player.track_index = index if count else -1
    player.track = player.track_list[index] if count else Track()
    player.mode = mode
    player.is_playlist = is_playlist
    player.state = State.Playing
    player.volume = 50
    player.queue = QueueManager()
    player._navigation_lock = threading.RLock()
    player._track_list_lock = threading.RLock()
    player._session_generation = 0
    player._request_lock = threading.RLock()
    player._request_generation = 0
    player._audio_started = False
    player._play_token = 0
    player._requested_track = None
    player._pending_playback_context = {}
    player._fading_out = False
    player._prefetch_lock = threading.Lock()
    player._prefetch_timer_lock = threading.Lock()
    player._prefetch_timer = None
    player.autoplay_gate = gate if gate is not None else Mock()
    player._engine = SimpleNamespace(volume=50, resume=Mock(), idle=False)
    player._play = Mock()
    player._schedule_prefetch = Mock()
    return player


def ids(player):
    return [(t.extra_info or {}).get("videoId") for t in player.track_list]
