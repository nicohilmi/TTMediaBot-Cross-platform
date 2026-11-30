"""Concurrent autoplay fetches used to add the same recommendations twice or more.

The duplicate check and the merge now happen in one place, Player.add_autoplay_tracks, under the
player's lock; the services only fetch.
"""
import threading
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from bot.player.track import Track
from bot.services.yt import YtService
from bot.services.ytm import YtmService
from tests.player_factory import ids, make_player


def _entries(prefix, count=20):
    return [
        {"videoId": f"{prefix}{i:02d}", "id": f"{prefix}{i:02d}", "title": f"Song {i}", "uploader": "A"}
        for i in range(count)
    ]


class _SlowRecommendations:
    def __init__(self, entries):
        self.entries = entries
        self.calls = 0

    def __call__(self, video_id, limit):
        self.calls += 1
        time.sleep(0.05)  # lets the other threads reach the merge at the same time
        return list(self.entries)


def _make(service_class, name):
    service = object.__new__(service_class)
    service.name = name
    player = make_player(1)
    player.track_list[0].service = name
    player.track_list[0].extra_info = {"videoId": "seed", "id": "seed"}
    service.bot = SimpleNamespace(player=player)
    return service


class AutoplayRaceTests(TestCase):
    def setUp(self):
        self.recommendations = _SlowRecommendations(_entries("rec"))
        patcher = patch("bot.services.youtube_search.music_recommendations", self.recommendations)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run_in_threads(self, service, video_ids, target=None):
        target = target or service._fetch_autoplay_sync
        threads = [threading.Thread(target=target, args=(v,)) for v in video_ids]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)

    def test_the_merge_is_safe_even_without_the_inflight_guard(self):
        """The services' own guard is not what protects the list: the player's lock is."""
        service = _make(YtService, "yt")
        service._get_recommendations = lambda video_id, limit=20: []
        self._run_in_threads(service, ["seed", "seed", "seed"], target=service._fetch_autoplay_unlocked)
        found = ids(service.bot.player)
        self.assertEqual(len(found), len(set(found)), f"duplicates in the list: {found}")

    def test_yt_same_video_fetched_three_times_adds_each_song_once(self):
        service = _make(YtService, "yt")
        self._run_in_threads(service, ["seed", "seed", "seed"])
        found = ids(service.bot.player)
        self.assertEqual(len(found), len(set(found)), f"duplicates in the list: {found}")
        self.assertEqual(self.recommendations.calls, 1)

    def test_yt_different_triggers_still_never_duplicate(self):
        service = _make(YtService, "yt")
        self._run_in_threads(service, ["seed", "other1", "other2"])
        found = ids(service.bot.player)
        self.assertEqual(len(found), len(set(found)), f"duplicates in the list: {found}")

    def test_ytm_same_video_fetched_three_times_adds_each_song_once(self):
        service = _make(YtmService, "ytm")
        self._run_in_threads(service, ["seed", "seed", "seed"])
        found = ids(service.bot.player)
        self.assertEqual(len(found), len(set(found)), f"duplicates in the list: {found}")

    def test_inflight_marker_is_released_after_a_failure(self):
        service = _make(YtService, "yt")

        def boom(video_id, limit):
            raise RuntimeError("bridge down")

        patch("bot.services.youtube_search.music_recommendations", boom).start()
        self.addCleanup(patch.stopall)
        service._get_recommendations = lambda video_id, limit=20: []
        service._fetch_autoplay_sync("seed")
        self.assertNotIn("seed", YtService._autoplay_inflight)
