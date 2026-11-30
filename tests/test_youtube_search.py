"""bot/services/youtube_search.py: py-yt-search and ytmusicapi results as bot entries.
The libraries are replaced by stand-ins, so no test needs the network or a login."""
import asyncio
from unittest import TestCase
from unittest.mock import patch

from bot import errors
from bot.services import youtube_search as ys


def video(video_id="dQw4w9WgXcQ", title="Song", duration="3:21", views="1,000 views", channel="Chan"):
    return {"type": "video", "id": video_id, "title": title, "duration": duration,
            "viewCount": {"text": views, "short": views}, "channel": {"name": channel, "id": "UC1"}}


class FakeVideosSearch:
    result = {"result": []}
    error = None
    calls = []
    closed = 0

    def __init__(self, query, limit=20, **kwargs):
        FakeVideosSearch.calls.append((query, limit, kwargs))

    async def next(self):
        if FakeVideosSearch.error:
            raise FakeVideosSearch.error
        return FakeVideosSearch.result


async def fake_close_session():
    FakeVideosSearch.closed += 1


class SearchVideosTests(TestCase):
    def setUp(self):
        FakeVideosSearch.result = {"result": []}
        FakeVideosSearch.error = None
        FakeVideosSearch.calls = []
        FakeVideosSearch.closed = 0
        patcher = patch.dict("sys.modules", {"py_yt": type("M", (), {"VideosSearch": FakeVideosSearch, "close_session": staticmethod(fake_close_session)})})
        patcher.start()
        self.addCleanup(patcher.stop)
        # every test has its own search worker; it is shut down (and its session closed) at the end
        worker = ys._SearchWorker()
        worker_patcher = patch.object(ys, "_worker", worker)
        worker_patcher.start()
        self.addCleanup(worker_patcher.stop)
        self.addCleanup(worker.shutdown)

    def test_results_become_entries(self):
        FakeVideosSearch.result = {"result": [video(), video("aaaaaaaaaaa", "Other", "1:02:03")]}
        entries = ys.search_videos("song", 5)
        self.assertEqual([e["videoId"] for e in entries], ["dQw4w9WgXcQ", "aaaaaaaaaaa"])
        first = entries[0]
        self.assertEqual((first["title"], first["uploader"], first["duration"], first["is_live"]), ("Song", "Chan", 201, False))
        self.assertEqual(first["webpage_url"], "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertEqual(entries[1]["duration"], 3723)

    def test_the_limit_is_applied_and_the_session_is_kept_open(self):
        FakeVideosSearch.result = {"result": [video(f"{i:011d}") for i in range(10)]}
        self.assertEqual(len(ys.search_videos("x", 3)), 3)
        self.assertEqual(FakeVideosSearch.closed, 0)  # closed at shutdown, not after each search

    def test_an_empty_result_is_an_empty_list(self):
        self.assertEqual(ys.search_videos("nothing", 5), [])
        self.assertEqual(ys.search_videos("   ", 5), [])

    def test_items_that_are_not_videos_are_ignored(self):
        FakeVideosSearch.result = {"result": [{"type": "channel", "id": "UCx"}, video("bad"), video(), None, "x"]}
        self.assertEqual([e["videoId"] for e in ys.search_videos("x", 5)], ["dQw4w9WgXcQ"])

    def test_a_broadcast_has_no_duration_and_is_watched(self):
        FakeVideosSearch.result = {"result": [video(duration=None, views="1,234 watching")]}
        self.assertTrue(ys.search_videos("x", 5)[0]["is_live"])
        FakeVideosSearch.result = {"result": [video(duration=None, views="No views")]}
        self.assertFalse(ys.search_videos("x", 5)[0]["is_live"])

    def test_broadcasts_come_first_when_the_query_asks_for_one(self):
        FakeVideosSearch.result = {"result": [video("aaaaaaaaaaa"), video("bbbbbbbbbbb", duration=None, views="5 watching")]}
        self.assertEqual([e["videoId"] for e in ys.search_videos("kompas live", 5)], ["bbbbbbbbbbb", "aaaaaaaaaaa"])
        self.assertEqual([e["videoId"] for e in ys.search_videos("kompas", 5)], ["aaaaaaaaaaa", "bbbbbbbbbbb"])

    def test_a_network_error_is_a_service_error(self):
        FakeVideosSearch.error = OSError("down")
        with self.assertRaises(errors.ServiceError) as caught:
            ys.search_videos("x", 5)
        self.assertIn("down", str(caught.exception))

    def test_an_unexpected_answer_is_an_empty_list(self):
        FakeVideosSearch.result = None
        self.assertEqual(ys.search_videos("x", 5), [])
        FakeVideosSearch.result = {"unexpected": True}
        self.assertEqual(ys.search_videos("x", 5), [])

    def test_it_works_when_a_loop_is_already_running_in_the_thread(self):
        FakeVideosSearch.result = {"result": [video()]}

        async def inside():
            return ys.search_videos("x", 1)

        self.assertEqual(len(asyncio.run(inside())), 1)

    def test_two_searches_in_a_row_work(self):
        FakeVideosSearch.result = {"result": [video()]}
        self.assertEqual(len(ys.search_videos("a", 1)), 1)
        self.assertEqual(len(ys.search_videos("b", 1)), 1)


class FakeYTMusic:
    songs = []
    videos = []
    watch = {"tracks": []}
    fail_radio = False
    calls = []

    def search(self, query, filter=None, limit=20):
        FakeYTMusic.calls.append(("search", query, filter, limit))
        return FakeYTMusic.songs if filter == "songs" else FakeYTMusic.videos

    def get_watch_playlist(self, videoId=None, radio=False, limit=25):
        FakeYTMusic.calls.append(("watch", videoId, radio, limit))
        if radio and FakeYTMusic.fail_radio:
            raise RuntimeError("no radio")
        return FakeYTMusic.watch


def song(video_id="J0pZqX0ITxg", title="Ela Vem", artists=("Mc G15", "Mc Livinho"), seconds=180):
    return {"videoId": video_id, "title": title, "artists": [{"name": a, "id": "x"} for a in artists],
            "duration_seconds": seconds, "album": {"name": "Album"}}


class MusicTests(TestCase):
    def setUp(self):
        FakeYTMusic.songs, FakeYTMusic.videos, FakeYTMusic.watch = [], [], {"tracks": []}
        FakeYTMusic.fail_radio, FakeYTMusic.calls = False, []
        patcher = patch.object(ys, "_music", lambda: FakeYTMusic())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_songs_become_entries_with_artists_and_album(self):
        FakeYTMusic.songs = [song()]
        entry = ys.search_music("ela vem", 1)[0]
        self.assertEqual(entry["videoId"], "J0pZqX0ITxg")
        self.assertEqual(entry["uploader"], "Mc G15, Mc Livinho")
        self.assertEqual([a["name"] for a in entry["artists"]], ["Mc G15", "Mc Livinho"])
        self.assertEqual((entry["album"], entry["duration"]), ("Album", 180))
        self.assertEqual(entry["webpage_url"], "https://www.youtube.com/watch?v=J0pZqX0ITxg")

    def test_videos_are_used_when_there_are_no_songs(self):
        FakeYTMusic.videos = [{"videoId": "dQw4w9WgXcQ", "title": "Clip", "artists": [], "duration": "3:21", "author": "Someone"}]
        entry = ys.search_music("clip", 3)[0]
        self.assertEqual((entry["uploader"], entry["duration"]), ("Someone", 201))
        self.assertEqual([c[2] for c in FakeYTMusic.calls], ["songs", "videos"])

    def test_nothing_found_is_an_empty_list_and_a_failure_is_a_service_error(self):
        self.assertEqual(ys.search_music("zzz", 3), [])
        self.assertEqual(ys.search_music("", 3), [])
        with patch.object(ys, "_music", side_effect=RuntimeError("blocked")):
            with self.assertRaises(errors.ServiceError):
                ys.search_music("x", 3)

    def test_items_without_a_video_id_are_dropped(self):
        FakeYTMusic.songs = [{"title": "no id"}, song()]
        self.assertEqual(len(ys.search_music("x", 5)), 1)

    def test_recommendations_skip_the_seed_and_respect_the_limit(self):
        FakeYTMusic.watch = {"tracks": [song("dQw4w9WgXcQ")] + [song(f"{i:011d}") for i in range(5)]}
        entries = ys.music_recommendations("dQw4w9WgXcQ", 3)
        self.assertEqual(len(entries), 3)
        self.assertNotIn("dQw4w9WgXcQ", [e["videoId"] for e in entries])

    def test_recommendations_fall_back_to_the_plain_watch_playlist(self):
        FakeYTMusic.fail_radio = True
        FakeYTMusic.watch = {"tracks": [song("aaaaaaaaaaa")]}
        self.assertEqual(len(ys.music_recommendations("dQw4w9WgXcQ", 5)), 1)
        self.assertEqual([c[2] for c in FakeYTMusic.calls], [True, False])

    def test_recommendations_for_a_bad_id_are_empty_without_a_request(self):
        self.assertEqual(ys.music_recommendations("not an id", 5), [])
        self.assertEqual(FakeYTMusic.calls, [])

    def test_a_recommendation_failure_is_a_service_error(self):
        with patch.object(ys, "_music", side_effect=RuntimeError("blocked")):
            with self.assertRaises(errors.ServiceError):
                ys.music_recommendations("dQw4w9WgXcQ", 5)


class SmallHelperTests(TestCase):
    def test_durations(self):
        for text, seconds in (("3:21", 201), ("1:02:03", 3723), ("0:05", 5), (None, 0), ("", 0), ("LIVE", 0), (90, 90)):
            with self.subTest(text=text):
                self.assertEqual(ys.parse_duration(text), seconds)

    def test_live_queries(self):
        for query in ("kompas tv live", "LIVE radio", "lofi 24/7", "siaran langsung tvri"):
            with self.subTest(query=query):
                self.assertTrue(ys.wants_live(query))
        for query in ("alive again", "olive", "delivery song"):
            with self.subTest(query=query):
                self.assertFalse(ys.wants_live(query))
