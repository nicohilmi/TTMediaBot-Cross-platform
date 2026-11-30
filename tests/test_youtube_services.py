"""yt / ytm services: no autoplay trigger of their own, live pages are not playlists."""
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from bot.player.enums import TrackType
from bot.services.yt import YtService
from bot.services.ytm import YtmService

LIVE_PAGE = "https://www.youtube.com/@KompasTV/live"


def make(cls, name):
    service = object.__new__(cls)
    service.name = name
    service.config = SimpleNamespace(search_results=1, cookiefile_path="")
    service.yt_config = service.config
    service.bot = SimpleNamespace(
        translator=SimpleNamespace(translate=lambda value: value),
        player=SimpleNamespace(is_playlist=False, track_list=[], track_index=0, autoplay_gate=Mock()),
        config=SimpleNamespace(player=SimpleNamespace(ffmpeg_path="")),
    )
    service._client = Mock()
    service._cookie_lock = None
    service._max_retries = 0
    return service


LIVE_STREAM = {
    "id": "liveid00001", "title": "KOMPAS TV LIVE", "uploader": "KOMPASTV", "is_live": True,
    "webpage_url": "https://www.youtube.com/watch?v=liveid00001",
    "url": "https://manifest.googlevideo.com/api/manifest/hls_playlist/expire/1/index.m3u8",
    "format": "hls",
}
SONG = {
    "id": "songid00001", "title": "Song", "uploader": "Artist", "is_live": False,
    "webpage_url": "https://www.youtube.com/watch?v=songid00001",
    "url": "https://rr1.googlevideo.com/videoplayback?itag=140", "format": "m4a",
}


class NoServiceSideTriggerTests(TestCase):
    def gate(self, service):
        return service.bot.player.autoplay_gate

    def test_the_old_async_trigger_is_gone(self):
        self.assertFalse(hasattr(YtService, "_fetch_autoplay_async"))
        self.assertFalse(hasattr(YtmService, "_fetch_autoplay_async"))

    def test_yt_get_never_asks_for_recommendations_live_or_not(self):
        for stream in (LIVE_STREAM, SONG):
            for process in (False, True):
                with self.subTest(live=stream["is_live"], process=process):
                    service = make(YtService, "yt")
                    service._client.resolve.return_value = dict(stream)
                    service._get_inner(stream["webpage_url"], None, process, time.perf_counter())
                    self.gate(service).request.assert_not_called()

    def test_yt_search_never_asks_for_recommendations(self):
        service = make(YtService, "yt")
        entries = [{"webpage_url": SONG["webpage_url"], "title": "Song", "id": "songid00001"}]
        with patch("bot.services.yt.youtube_search.search_videos", return_value=entries):
            service.search("song")
        self.gate(service).request.assert_not_called()

    def test_ytm_get_and_search_never_ask_for_recommendations(self):
        service = make(YtmService, "ytm")
        service._client.resolve.return_value = dict(SONG)
        service.get("", extra_info={"videoId": "songid00001"}, process=True)
        service.get("https://music.youtube.com/watch?v=songid00001")
        results = [{"videoId": "songid00001", "title": "Song"}]
        with patch("bot.services.ytm.youtube_search.search_music", return_value=results):
            service.search("song")
        self.gate(service).request.assert_not_called()

    def test_a_live_stream_resolves_as_live_in_both_services(self):
        for cls, name in ((YtService, "yt"), (YtmService, "ytm")):
            with self.subTest(service=name):
                service = make(cls, name)
                service._client.resolve.return_value = dict(LIVE_STREAM)
                if cls is YtService:
                    track = service._get_inner(LIVE_STREAM["webpage_url"], None, True, time.perf_counter())[0]
                else:
                    track = service.get("", extra_info={"videoId": "liveid00001"}, process=True)[0]
                self.assertEqual(track.type, TrackType.Live)


class ChannelLivePageTests(TestCase):
    def test_ytm_treats_a_channel_live_page_as_one_broadcast_not_a_playlist(self):
        service = make(YtmService, "ytm")
        tracks = service.get(LIVE_PAGE)
        service._client.playlist.assert_not_called()
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0].type, TrackType.Dynamic)  # resolved (and seen to be live) at play time
        self.assertEqual(tracks[0]._url, LIVE_PAGE)

    def test_ytm_still_expands_real_playlists_and_channels(self):
        for url in (
            "https://music.youtube.com/playlist?list=PL123",
            "https://www.youtube.com/@KompasTV",
            "https://www.youtube.com/@KompasTV/videos",
        ):
            with self.subTest(url=url):
                service = make(YtmService, "ytm")
                service._client.playlist.return_value = {"title": "T", "entries": [{"title": "a", "webpage_url": "https://www.youtube.com/watch?v=a"}]}
                service.get(url)
                service._client.playlist.assert_called_once_with(url)

    def test_yt_and_ytm_agree_on_the_live_page(self):
        service = make(YtService, "yt")
        service._client.resolve.return_value = dict(LIVE_STREAM)
        service._get_inner(LIVE_PAGE, None, False, time.perf_counter())
        service._client.playlist.assert_not_called()
