from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from bot.services.ytm import YtmService


class YtmServiceSearchTests(TestCase):
    def setUp(self):
        self.service = object.__new__(YtmService)
        self.service.name = "ytm"
        self.service.config = SimpleNamespace(search_results=1)
        self.service.bot = SimpleNamespace(
            translator=SimpleNamespace(translate=lambda value: value)
        )
        self.service._fetch_autoplay_async = lambda video_id: None

    def test_search_uses_ytmusicapi_and_preserves_artist_metadata(self):
        entries = [{
            "videoId": "J0pZqX0ITxg",
            "title": "Ela Vem",
            "artists": [{"name": "Mc G15"}, {"name": "Mc Livinho"}],
            "webpage_url": "https://www.youtube.com/watch?v=J0pZqX0ITxg",
        }]
        with patch("bot.services.ytm.youtube_search.search_music", return_value=entries) as search:
            tracks = self.service.search("ela vem")

        search.assert_called_once_with("ela vem", 1)
        self.assertEqual(tracks[0].name, "Ela Vem - Mc G15, Mc Livinho")
        self.assertEqual(tracks[0].extra_info["videoId"], "J0pZqX0ITxg")
        self.assertEqual(tracks[0]._url, "https://www.youtube.com/watch?v=J0pZqX0ITxg")  # fetched when played

    def test_a_search_without_results_is_nothing_found(self):
        from bot import errors

        with patch("bot.services.ytm.youtube_search.search_music", return_value=[]):
            with self.assertRaises(errors.NothingFoundError):
                self.service.search("zzzz")

    def test_recommendation_tracks_come_from_ytmusicapi(self):
        entries = [{
            "videoId": "48Lrud3Bxpc",
            "title": "Ela Vem (SET DJ NENE)",
            "uploader": "Mc Kevin",
            "webpage_url": "https://www.youtube.com/watch?v=48Lrud3Bxpc",
        }]
        with patch("bot.services.ytm.youtube_search.music_recommendations", return_value=entries) as recs:
            tracks = self.service._get_recommendation_tracks("J0pZqX0ITxg", 15)

        recs.assert_called_once_with("J0pZqX0ITxg", 15)
        self.assertEqual(tracks[0].name, "Ela Vem (SET DJ NENE) - Mc Kevin")
