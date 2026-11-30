"""Streamer.get picks the service for a link: enabled only, default first, music.youtube.com is YTM's."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from bot import errors
from bot.modules.streamer import Streamer
from bot.player.enums import TrackType
from bot.player.track import Track

YT_HOSTS = ["youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "music.youtube.com"]
YTM_HOSTS = ["music.youtube.com", "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"]


def fake_service(name, hostnames, enabled=True, error=None):
    service = SimpleNamespace(name=name, hostnames=hostnames, is_enabled=enabled, error_message="")
    service.get = Mock(
        side_effect=error,
        return_value=[Track(service=name, url=f"https://media.test/{name}", name=name, type=TrackType.Default)],
    )
    return service


def make_streamer(default="yt", yt=True, ytm=True, yt_error=None, ytm_error=None):
    services = {
        "yt": fake_service("yt", YT_HOSTS, yt, yt_error),
        "ytm": fake_service("ytm", YTM_HOSTS, ytm, ytm_error),
    }
    manager = SimpleNamespace(services=services, service=services[default])
    streamer = object.__new__(Streamer)
    streamer.allowed_schemes = ["http", "https", "rtmp", "rtsp"]
    streamer.config = SimpleNamespace()
    streamer.service_manager = manager
    streamer.stream_resolvers = SimpleNamespace(resolve=Mock(return_value=None))
    return streamer, services


def used(services):
    return [name for name, service in services.items() if service.get.called]


class RoutingTests(TestCase):
    def test_music_youtube_goes_to_ytm_even_when_yt_is_the_default(self):
        streamer, services = make_streamer(default="yt")
        tracks = streamer.get("https://music.youtube.com/watch?v=abc", False)
        self.assertEqual(used(services), ["ytm"])
        self.assertEqual(tracks[0].service, "ytm")

    def test_music_youtube_with_ytm_as_default(self):
        streamer, services = make_streamer(default="ytm")
        streamer.get("https://music.youtube.com/watch?v=abc", False)
        self.assertEqual(used(services), ["ytm"])

    def test_music_youtube_with_ytm_disabled_falls_back_to_yt(self):
        streamer, services = make_streamer(default="yt", ytm=False)
        tracks = streamer.get("https://music.youtube.com/watch?v=abc", False)
        self.assertEqual(used(services), ["yt"])
        self.assertEqual(tracks[0].service, "yt")

    def test_a_disabled_service_is_never_tried(self):
        streamer, services = make_streamer(default="yt", yt=False)
        streamer.get("https://www.youtube.com/watch?v=abc", False)
        self.assertEqual(used(services), ["ytm"])

    def test_youtube_com_follows_the_default_service(self):
        for default in ("yt", "ytm"):
            for url in ("https://www.youtube.com/watch?v=abc", "https://youtu.be/abc", "https://youtube.com/watch?v=abc"):
                with self.subTest(default=default, url=url):
                    streamer, services = make_streamer(default=default)
                    streamer.get(url, False)
                    self.assertEqual(used(services), [default])

    def test_an_error_of_the_first_service_falls_through_to_the_other_enabled_one(self):
        streamer, services = make_streamer(default="yt", yt_error=errors.ServiceError("down"))
        tracks = streamer.get("https://www.youtube.com/watch?v=abc", False)
        self.assertEqual(used(services), ["yt", "ytm"])
        self.assertEqual(tracks[0].service, "ytm")

    def test_the_track_comes_from_the_service_that_was_used(self):
        streamer, _ = make_streamer(default="ytm")
        self.assertEqual(streamer.get("https://youtu.be/abc", False)[0].service, "ytm")

    def test_both_services_disabled_gives_an_informative_error(self):
        streamer, services = make_streamer(yt=False, ytm=False)
        services["yt"].error_message = "yt-dlp is missing"
        with self.assertRaises(errors.ServiceError) as caught:
            streamer.get("https://www.youtube.com/watch?v=abc", False)
        self.assertIn("disabled", str(caught.exception))
        self.assertIn("yt-dlp is missing", str(caught.exception))
        self.assertEqual(used(services), [])

    def test_a_non_youtube_link_is_unchanged(self):
        streamer, services = make_streamer(yt=False, ytm=False)
        tracks = streamer.get("https://radio.example.test/stream.mp3", False)
        self.assertEqual(used(services), [])
        self.assertEqual(tracks[0].type, TrackType.Direct)
        self.assertEqual(tracks[0].url, "https://radio.example.test/stream.mp3")

    def test_a_non_youtube_link_still_uses_the_resolvers(self):
        streamer, _ = make_streamer()
        streamer.stream_resolvers.resolve = Mock(
            return_value=SimpleNamespace(url="https://cdn.test/a.mp3", name="A", format="mp3", http_headers=None)
        )
        tracks = streamer.get("https://radio.example.test/page", False)
        self.assertEqual(tracks[0].url, "https://cdn.test/a.mp3")

    def test_an_unexpected_error_keeps_returning_the_plain_link(self):
        streamer, _ = make_streamer(yt_error=RuntimeError("boom"))
        tracks = streamer.get("https://www.youtube.com/watch?v=abc", False)
        self.assertEqual(tracks[0].type, TrackType.Direct)
