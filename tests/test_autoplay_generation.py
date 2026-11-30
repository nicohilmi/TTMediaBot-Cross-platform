"""Autoplay: when it applies, the generation guard, and prefetch/autoplay start at playback-restart."""
import threading
from functools import partial
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from bot.player import Player
from bot.player.enums import Mode, TrackType
from bot.player.track import Track
from tests.player_factory import ids, make_player, make_track


def recs(prefix="r", count=8):
    return [make_track(f"{prefix}{i:02d}") for i in range(count)]


def player_with_service(**kwargs):
    player = make_player(**kwargs)
    service = SimpleNamespace(name="yt", _fetch_autoplay_sync=Mock())
    player.bot = SimpleNamespace(
        service_manager=SimpleNamespace(service=service, get_service_by_name=lambda name: service)
    )
    return player, service


class WhenAutoplayAppliesTests(TestCase):
    def test_an_ordinary_track_asks_for_recommendations(self):
        player, service = player_with_service(count=1)
        player._check_and_trigger_autoplay()
        player.autoplay_gate.request.assert_called_once()
        fetch, video_id = player.autoplay_gate.request.call_args.args
        self.assertEqual(video_id, "s00")
        self.assertIsInstance(fetch, partial)
        self.assertEqual(fetch.keywords["generation"], player.autoplay_generation())

    def test_a_live_stream_never_asks(self):
        for how in ("type", "flag"):
            with self.subTest(how=how):
                player, service = player_with_service(count=1)
                if how == "type":
                    player.track.type = TrackType.Live
                else:
                    player.track.extra_info = {"videoId": "s00", "is_live": True}
                self.assertFalse(player.autoplay_needed())
                player._check_and_trigger_autoplay()
                player.autoplay_gate.request.assert_not_called()

    def test_repeat_track_single_track_and_playlists_never_ask(self):
        for label, change in (
            ("repeat", {"mode": Mode.RepeatTrack}),
            ("single", {"mode": Mode.SingleTrack}),
            ("playlist", {"is_playlist": True}),
        ):
            with self.subTest(case=label):
                player, service = player_with_service(count=1)
                for key, value in change.items():
                    setattr(player, key, value)
                player._check_and_trigger_autoplay()
                player.autoplay_gate.request.assert_not_called()
                self.assertEqual(player.add_autoplay_tracks(recs(), "s00", player.autoplay_generation()), 0)
                self.assertEqual(ids(player), ["s00"])

    def test_the_manual_end_of_list_refill_follows_the_same_rules(self):
        for change in ({"mode": Mode.RepeatTrack}, {"is_playlist": True}):
            player, service = player_with_service(count=1)
            for key, value in change.items():
                setattr(player, key, value)
            self.assertFalse(player._replenish_autoplay_sync())
            service._fetch_autoplay_sync.assert_not_called()
        player, service = player_with_service(count=1)
        player.track.type = TrackType.Live
        self.assertFalse(player._replenish_autoplay_sync())
        service._fetch_autoplay_sync.assert_not_called()

    def test_a_long_list_is_left_alone(self):
        player, _ = player_with_service(count=30, index=2)
        player._check_and_trigger_autoplay()
        player.autoplay_gate.request.assert_not_called()

    def test_queue_songs_are_played_before_recommendations(self):
        player = make_player(count=1)
        queued = make_track("q01")
        player.queue.add(queued)
        player.add_autoplay_tracks(recs(), "s00", player.autoplay_generation())
        player.next()
        self.assertIs(player.track, queued)  # the queue first, whatever autoplay added
        self.assertEqual(player.track_list, [queued])
        player.queue.add(make_track("q02"))
        player.next()
        self.assertEqual(player.track.extra_info["videoId"], "q02")


class GenerationGuardTests(TestCase):
    def test_a_result_for_an_older_session_is_dropped(self):
        player = make_player(count=1)
        generation = player.autoplay_generation()  # the request is made under this session
        new_list = [make_track("n00")]
        player.play(new_list)  # the user plays something else meanwhile
        added = player.add_autoplay_tracks(recs(), "s00", generation)
        self.assertEqual(added, 0)
        self.assertEqual(player.track_list, new_list)

    def test_stop_ends_the_session_too(self):
        player = make_player(count=1)
        player._engine.stop = Mock()
        player.state = player.state
        generation = player.autoplay_generation()
        player.stop()
        self.assertNotEqual(player.autoplay_generation(), generation)
        self.assertEqual(player.add_autoplay_tracks(recs(), "s00", generation), 0)
        self.assertEqual(player.track_list, [])

    def test_a_track_taken_from_the_queue_starts_a_new_session(self):
        player = make_player(count=1)
        player.queue.add(make_track("q01"))
        generation = player.autoplay_generation()
        player.next()
        self.assertNotEqual(player.autoplay_generation(), generation)
        self.assertEqual(player.add_autoplay_tracks(recs(), "s00", generation), 0)

    def test_next_and_previous_stay_in_the_same_session(self):
        player = make_player(count=3, index=1)
        generation = player.autoplay_generation()
        player.next()
        player.previous()
        self.assertEqual(player.autoplay_generation(), generation)

    def test_a_trigger_that_is_not_in_the_list_is_dropped(self):
        player = make_player(count=1)
        self.assertEqual(player.add_autoplay_tracks(recs(), "somebody-else", player.autoplay_generation()), 0)
        self.assertEqual(ids(player), ["s00"])

    def test_a_list_that_was_refilled_meanwhile_is_left_alone(self):
        player = make_player(count=30, index=0)
        self.assertEqual(player.add_autoplay_tracks(recs(), "s00", player.autoplay_generation()), 0)
        self.assertEqual(len(player.track_list), 30)

    def test_the_same_recommendations_twice_add_each_song_once(self):
        player = make_player(count=1)
        generation = player.autoplay_generation()
        offered = recs(count=8)
        first = player.add_autoplay_tracks(offered, "s00", generation)
        second = player.add_autoplay_tracks(offered, "s00", generation)
        self.assertEqual(first, 8)
        self.assertEqual(second, 0)
        self.assertEqual(len(ids(player)), len(set(ids(player))))

    def test_the_current_song_and_duplicates_inside_the_offer_are_not_added(self):
        player = make_player(count=1)
        offered = [make_track("s00"), make_track("x01"), make_track("x01"), make_track("x02")]
        player.add_autoplay_tracks(offered, "s00", player.autoplay_generation())
        self.assertEqual(ids(player), ["s00", "x01", "x02"])

    def test_one_merge_adds_at_most_fifteen(self):
        player = make_player(count=1)
        player.add_autoplay_tracks(recs(count=40), "s00", player.autoplay_generation())
        self.assertEqual(len(player.track_list), 16)

    def test_concurrent_merges_never_duplicate(self):
        player = make_player(count=1)
        generation = player.autoplay_generation()
        offered = recs(count=12)
        threads = [
            threading.Thread(target=player.add_autoplay_tracks, args=(list(offered), "s00", generation))
            for _ in range(6)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(len(ids(player)), len(set(ids(player))))

    def test_a_merge_never_touches_a_list_of_a_session_that_ended_during_it(self):
        player = make_player(count=1)
        generation = player.autoplay_generation()
        old_list = player.track_list
        player.play([make_track("n00")])
        player.add_autoplay_tracks(recs(), "s00", generation)
        self.assertEqual(len(old_list), 1)
        self.assertEqual(ids(player), ["n00"])


class PlaybackRestartTests(TestCase):
    def test_playback_restart_starts_autoplay_and_prefetch(self):
        player = make_player(count=1)
        player._check_and_trigger_autoplay = Mock()
        player._refresh_in_progress = False
        player.track._stream_refresh_attempted = True
        player._log_playback_timing = Mock()
        player._on_engine_event("playback-restart")
        player._check_and_trigger_autoplay.assert_called_once_with()
        player._schedule_prefetch.assert_called_once_with()
        self.assertTrue(player._audio_started)

    def test_other_engine_events_start_nothing(self):
        player = make_player(count=1)
        player._check_and_trigger_autoplay = Mock()
        player._log_playback_timing = Mock()
        for event in ("start-file", "audio-reconfig", "file-loaded"):
            player._on_engine_event(event)
        player._check_and_trigger_autoplay.assert_not_called()
        player._schedule_prefetch.assert_not_called()
        self.assertFalse(player._audio_started)

    def test_submitting_a_stream_starts_neither_autoplay_nor_prefetch(self):
        player = make_player(count=2)
        player._engine = SimpleNamespace(play=Mock(), volume=50)
        player._check_and_trigger_autoplay = Mock()
        player._playback_trace_lock = threading.Lock()
        player._playback_trace_counter = 0
        player._playback_trace = {}
        player._refresh_in_progress = False
        player._default_user_agent = "UA"
        player.cache = SimpleNamespace(recents=[])
        player.cache_manager = SimpleNamespace(save=Mock())
        player._audio_started = True
        Player._play(player, "https://x.test/a.mp3")
        player._engine.play.assert_called_once()
        player._schedule_prefetch.assert_not_called()
        player._check_and_trigger_autoplay.assert_not_called()
        self.assertFalse(player._audio_started)  # until the engine reports the first audio

    def test_play_by_index_does_not_trigger_autoplay(self):
        player = make_player(count=3, index=0)
        player._check_and_trigger_autoplay = Mock()
        player.play_by_index(1)
        player._check_and_trigger_autoplay.assert_not_called()


class LazyTrack:
    """Counts how often its media link was asked for."""

    def __init__(self, name):
        self.name = name
        self.service = "yt"
        self._is_fetched = False
        self.fetches = 0
        self.extra_info = {"videoId": name}

    @property
    def url(self):
        self.fetches += 1
        self._is_fetched = True
        return "https://x.test/" + self.name


def prefetch_player(count=3, index=0, mode=Mode.TrackList, audible=True):
    player = make_player(count=count, index=index, mode=mode)
    player.track_list = [LazyTrack(f"t{i}") for i in range(count)]
    player.track = player.track_list[index]
    player._audio_started = audible
    return player


class PrefetchTests(TestCase):
    def test_nothing_is_prefetched_before_the_first_audio(self):
        player = prefetch_player(audible=False)
        player._prefetch_next_track()
        self.assertEqual([t.fetches for t in player.track_list], [0, 0, 0])

    def test_the_next_track_is_prefetched_once_audio_runs(self):
        player = prefetch_player(audible=True)
        player._prefetch_next_track()
        self.assertEqual([t.fetches for t in player.track_list], [0, 1, 0])

    def test_repeat_track_prefetches_the_track_that_repeats(self):
        player = prefetch_player(index=1, mode=Mode.RepeatTrack)
        player._prefetch_next_track()
        self.assertEqual([t.fetches for t in player.track_list], [0, 1, 0])

    def test_a_queued_song_is_the_one_that_is_prefetched(self):
        player = prefetch_player()
        queued = LazyTrack("queued")
        player.queue.add(queued)
        player._prefetch_next_track()
        self.assertEqual(queued.fetches, 1)
        self.assertEqual([t.fetches for t in player.track_list], [0, 0, 0])

    def test_repeat_track_list_wraps_to_the_first(self):
        player = prefetch_player(index=2, mode=Mode.RepeatTrackList)
        player._prefetch_next_track()
        self.assertEqual([t.fetches for t in player.track_list], [1, 0, 0])

    def test_a_merge_does_not_start_a_prefetch_before_the_first_audio(self):
        player = make_player(count=1)
        player._audio_started = False
        player.add_autoplay_tracks(recs(), "s00", player.autoplay_generation())
        player._schedule_prefetch.assert_not_called()

    def test_a_merge_that_gives_the_playing_song_its_first_next_track_prefetches_it(self):
        player = make_player(count=1)
        player._audio_started = True
        player.add_autoplay_tracks(recs(), "s00", player.autoplay_generation())
        player._schedule_prefetch.assert_called_once_with()

    def test_a_merge_does_not_prefetch_when_a_next_track_already_existed(self):
        player = make_player(count=3, index=0)
        player._audio_started = True
        player.add_autoplay_tracks(recs(), "s00", player.autoplay_generation())
        player._schedule_prefetch.assert_not_called()
