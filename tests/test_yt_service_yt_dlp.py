"""YtService and YtmService on top of the shared yt-dlp client (the client is a mock)."""
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from bot import errors
from bot.player.enums import TrackType
from bot.player.track import Track
from bot.services.yt import YtService
from bot.services.ytm import YtmService

VID = "dQw4w9WgXcQ"
MEDIA = "https://rr1.googlevideo.com/videoplayback?expire=1900000000&itag=140"


def stream(**extra):
    base = {"id": VID, "videoId": VID, "title": "Song", "uploader": "Artist", "duration": 200, "is_live": False,
            "webpage_url": f"https://www.youtube.com/watch?v={VID}", "url": MEDIA, "http_headers": {"User-Agent": "UA"},
            "protocol": "https", "ext": "m4a", "format": "m4a"}
    base.update(extra)
    return base


def make(cls, name):
    service = object.__new__(cls)
    service.name = name
    service.config = SimpleNamespace(search_results=2, cookiefile_path="")
    service.yt_config = service.config
    service.bot = SimpleNamespace(
        translator=SimpleNamespace(translate=lambda value: value),
        player=SimpleNamespace(is_playlist=False, track_list=[], track_index=0),
        config=SimpleNamespace(player=SimpleNamespace(ffmpeg_path="")),
    )
    service._client = Mock()
    service._cookie_lock = None
    service._max_retries = 2
    service._fetch_autoplay_async = Mock()
    return service


class YtServiceTests(TestCase):
    def setUp(self):
        self.service = make(YtService, "yt")

    def get(self, url="", info=None, process=False):
        return self.service._get_inner(url, info, process, time.perf_counter())

    def test_a_video_link_is_resolved_once_and_queued_without_its_media_link(self):
        self.service._client.resolve.return_value = stream()
        tracks = self.get(f"https://youtu.be/{VID}")
        self.service._client.resolve.assert_called_once_with(url=f"https://youtu.be/{VID}")
        self.assertEqual(tracks[0].name, "Song - Artist")
        self.assertEqual(tracks[0].type, TrackType.Dynamic)
        for key in ("url", "http_headers", "protocol", "format", "ext", "cache_expires_at_ms"):
            self.assertNotIn(key, tracks[0].extra_info)
        self.assertEqual(tracks[0].extra_info["videoId"], VID)

    def test_playing_a_queued_track_asks_for_the_link_by_video_id(self):
        self.service._client.resolve.return_value = stream()
        track = self.get("", {"videoId": VID, "title": "Song"}, process=True)[0]
        self.service._client.resolve.assert_called_once_with(video_id=VID)
        self.assertEqual(track.type, TrackType.Default)
        self.assertEqual(track._url, MEDIA)
        self.assertEqual(track.extra_info["http_headers"], {"User-Agent": "UA"})

    def test_a_broadcast_is_a_live_track_and_keeps_the_hls_format(self):
        self.service._client.resolve.return_value = stream(is_live=True, format="hls", protocol="m3u8_native",
                                                          url="https://manifest.googlevideo.com/index.m3u8")
        track = self.get("", {"videoId": VID}, process=True)[0]
        self.assertEqual(track.type, TrackType.Live)
        self.assertEqual(track.extra_info["format"], "hls")

    def test_no_link_is_an_error(self):
        self.service._client.resolve.return_value = stream(url="")
        with self.assertRaises(errors.ServiceError):
            self.get("", {"videoId": VID}, process=True)

    def test_playing_without_any_id_or_url_is_an_error(self):
        with self.assertRaises(errors.ServiceError):
            self.get("", {"title": "x"}, process=True)

    def test_a_playlist_link_lists_its_videos(self):
        self.service._client.playlist.return_value = {"title": "List", "uploader": "U", "entries": [
            {"id": VID, "videoId": VID, "title": "One", "webpage_url": f"https://www.youtube.com/watch?v={VID}"}]}
        tracks = self.get("https://www.youtube.com/playlist?list=PL1")
        self.assertEqual(tracks[0].name, "One")
        self.assertEqual(tracks[0].extra_info["playlist_title"], "List")
        self.service._client.resolve.assert_not_called()

    def test_an_authentication_error_is_retried_and_then_raised(self):
        self.service._client.resolve.side_effect = errors.ServiceError("Sign in to confirm you're not a bot")
        with patch("bot.services.yt.time.sleep") as sleep:
            with self.assertRaises(errors.ServiceError):
                self.service.get(f"https://youtu.be/{VID}")
        self.assertEqual(self.service._client.resolve.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_other_errors_are_not_retried(self):
        self.service._client.resolve.side_effect = errors.ServiceError("Video unavailable")
        with patch("bot.services.yt.time.sleep") as sleep:
            with self.assertRaises(errors.ServiceError):
                self.service.get(f"https://youtu.be/{VID}")
        self.assertEqual(self.service._client.resolve.call_count, 1)
        sleep.assert_not_called()

    def test_a_retry_after_an_auth_error_can_succeed(self):
        self.service._client.resolve.side_effect = [errors.ServiceError("Sign in to confirm"), stream()]
        with patch("bot.services.yt.time.sleep"):
            self.assertEqual(self.service.get(f"https://youtu.be/{VID}")[0].name, "Song - Artist")

    def test_search_uses_py_yt_search_and_builds_queued_tracks(self):
        entries = [{"id": VID, "videoId": VID, "title": "Song", "uploader": "Artist", "duration": 200, "is_live": False,
                    "webpage_url": f"https://www.youtube.com/watch?v={VID}"}]
        with patch("bot.services.yt.youtube_search.search_videos", return_value=entries) as search:
            tracks = self.service.search("song", 1)
        search.assert_any_call("song", 1)
        self.assertEqual(tracks[0].name, "Song - Artist")
        self.assertEqual(tracks[0].type, TrackType.Dynamic)

    def test_an_empty_search_is_nothing_found(self):
        with patch("bot.services.yt.youtube_search.search_videos", return_value=[]):
            with self.assertRaises(errors.NothingFoundError):
                self.service.search("zzzz", 1)

    def test_a_search_failure_is_reported_as_a_failure_not_as_nothing_found(self):
        with patch("bot.services.yt.youtube_search.search_videos", side_effect=errors.ServiceError("down")):
            with self.assertRaises(errors.ServiceError) as caught:
                self.service.search("x", 1)
        self.assertNotIsInstance(caught.exception, errors.NothingFoundError)

    def test_a_download_uses_the_watch_link_and_the_shared_client(self):
        track = Track(service="yt", url="x", name="Song", extra_info={"videoId": VID})
        self.service.download(track, "/tmp/a.mp3", video=True)
        self.service._client.download.assert_called_once_with(f"https://www.youtube.com/watch?v={VID}", "/tmp/a.mp3", video=True)

    def test_initialize_builds_the_client_with_the_cookie_file_and_ffmpeg_path(self):
        self.service.config.cookiefile_path = "data/cookies.txt"
        self.service.bot.config.player.ffmpeg_path = "C:\\ffmpeg\\ffmpeg.exe"
        with patch("bot.services.yt.YtDlpClient") as client_class:
            self.service.initialize()
        client_class.assert_called_once_with("data/cookies.txt", ffmpeg_path="C:\\ffmpeg\\ffmpeg.exe")


class YtmServiceTests(TestCase):
    def setUp(self):
        self.service = make(YtmService, "ytm")

    def test_playing_resolves_with_yt_dlp(self):
        self.service._client.resolve.return_value = stream()
        track = self.service.get("", {"videoId": VID, "title": "Song"}, process=True)[0]
        self.assertEqual(track._url, MEDIA)
        self.assertEqual(track.type, TrackType.Default)

    def test_a_download_uses_the_shared_client(self):
        track = Track(service="ytm", url="x", name="Song", extra_info={"videoId": VID})
        self.service.download(track, "/tmp/a.mp3")
        self.service._client.download.assert_called_once()

    def test_initialize_builds_the_client(self):
        with patch("bot.services.ytm.YtDlpClient") as client_class:
            self.service.initialize()
        self.assertEqual(client_class.call_count, 1)
