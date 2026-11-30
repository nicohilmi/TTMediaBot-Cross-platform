"""bot/services/yt_dlp_client.py: the shared yt-dlp configuration. No test uses the network:
yt-dlp's format selector is exercised with the real library on made-up formats, and the
extraction itself is replaced by a stand-in for ``YoutubeDL``."""
import os
import tempfile
import time
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from bot import errors
from bot.services import yt_dlp_client as c

HLS_URL = "https://manifest.googlevideo.com/api/manifest/hls_playlist/expire/1900000000/itag/91/playlist/index.m3u8"
FAR = int(time.time()) + 6 * 3600


def audio_format(format_id, protocol="https", abr=128, ext="m4a", vcodec="none", acodec="mp4a", **extra):
    return {"format_id": format_id, "url": f"https://x.test/{format_id}", "ext": ext, "protocol": protocol,
            "abr": abr, "vcodec": vcodec, "acodec": acodec, **extra}


def select(selector, formats):
    ydl = YoutubeDL({"quiet": True, "logger": c._YtDlpLogger()})
    chosen = ydl.build_format_selector(selector)
    result = []
    for item in chosen({"formats": formats, "incomplete_formats": False, "has_merged_format": False}):
        result.append([f["format_id"] for f in item["requested_formats"]] if "requested_formats" in item else item["format_id"])
    return result


class FakeYDL:
    """Stands in for YoutubeDL. ``handler(ydl, url, download, process)`` returns the info."""
    handler = None
    instances = []

    def __init__(self, params):
        self.params = params
        FakeYDL.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False, process=True):
        self.url, self.download, self.process = url, download, process
        return FakeYDL.handler(self, url, download, process)


def video_info(video_id="dQw4w9WgXcQ", **extra):
    info = {"id": video_id, "title": "Song", "uploader": "Artist", "duration": 200,
            "webpage_url": f"https://www.youtube.com/watch?v={video_id}", "ext": "m4a", "protocol": "https",
            "url": f"https://rr1.googlevideo.com/videoplayback?expire={FAR}&itag=140",
            "http_headers": {"User-Agent": "UA"}}
    info.update(extra)
    return info


class ClientTestCase(TestCase):
    def setUp(self):
        FakeYDL.instances = []
        for target, value in (
            ("bot.services.yt_dlp_client.YoutubeDL", FakeYDL),
            ("bot.services.yt_dlp_client.find_ffmpeg_location", lambda configured="": "/opt/ffmpeg"),
            ("bot.services.yt_dlp_client.find_deno", lambda configured="": "/opt/deno"),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = c.YtDlpClient()


class SelectorTests(TestCase):
    DIRECT = [audio_format("251", ext="webm", acodec="opus", abr=130), audio_format("140"),
              audio_format("hls-audio", protocol="m3u8_native", abr=256),
              audio_format("18", vcodec="avc1", height=360), audio_format("137", vcodec="avc1", acodec="none", height=1080)]

    def test_the_selectors_are_the_documented_ones(self):
        self.assertEqual(c.PLAYBACK_FORMAT, "bestaudio[protocol!=m3u8_native][protocol!=m3u8]/bestaudio/best")
        self.assertEqual(c.AUDIO_DOWNLOAD_FORMAT, "bestaudio/best")
        self.assertEqual(c.VIDEO_DOWNLOAD_FORMAT, "bestvideo+bestaudio/best")

    def test_playback_takes_a_direct_audio_file_even_when_an_hls_one_has_more_bitrate(self):
        self.assertEqual(select(c.PLAYBACK_FORMAT, self.DIRECT), ["140"])

    def test_playback_falls_back_to_hls_when_it_is_all_there_is(self):
        only_hls = [f for f in self.DIRECT if f["protocol"] == "m3u8_native"]
        self.assertEqual(select(c.PLAYBACK_FORMAT, only_hls), ["hls-audio"])

    def test_playback_never_asks_for_separate_video_and_audio(self):
        self.assertNotIn("+", c.PLAYBACK_FORMAT)
        self.assertTrue(all(isinstance(x, str) for x in select(c.PLAYBACK_FORMAT, self.DIRECT)))

    def test_video_download_merges_a_video_with_an_audio_stream(self):
        chosen = select(c.VIDEO_DOWNLOAD_FORMAT, self.DIRECT)
        self.assertEqual(len(chosen), 1)
        self.assertEqual(chosen[0][0], "137")
        self.assertEqual(len(chosen[0]), 2)

    def test_audio_download_takes_an_audio_only_format(self):
        chosen = select(c.AUDIO_DOWNLOAD_FORMAT, self.DIRECT)
        self.assertIn(chosen[0], ("251", "140", "hls-audio"))


class HelperTests(TestCase):
    def test_video_ids(self):
        vid = "dQw4w9WgXcQ"
        for value in (vid, f"https://www.youtube.com/watch?v={vid}&list=PL1", f"https://youtu.be/{vid}?t=3",
                      f"https://www.youtube.com/shorts/{vid}", f"https://www.youtube.com/live/{vid}",
                      f"https://music.youtube.com/watch?v={vid}"):
            with self.subTest(value=value):
                self.assertEqual(c.extract_video_id(value), vid)
        for value in ("", "hello", "https://example.com/", "https://www.youtube.com/@KompasTV", None):
            with self.subTest(value=value):
                self.assertEqual(c.extract_video_id(value), "")

    def test_playlist_urls(self):
        uc = "UC" + "a" * 22
        self.assertEqual(c.normalize_playlist_url(uc), "https://www.youtube.com/playlist?list=UU" + "a" * 22)
        self.assertEqual(c.normalize_playlist_url(f"https://www.youtube.com/channel/{uc}"), "https://www.youtube.com/playlist?list=UU" + "a" * 22)
        self.assertEqual(c.normalize_playlist_url("https://www.youtube.com/@Kompas"), "https://www.youtube.com/@Kompas/videos")
        self.assertEqual(c.normalize_playlist_url("https://www.youtube.com/c/Name/"), "https://www.youtube.com/c/Name/videos")
        for same in ("https://www.youtube.com/playlist?list=PL1", "https://www.youtube.com/@Kompas/streams",
                     "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1"):
            self.assertEqual(c.normalize_playlist_url(same), same)

    def test_cache_lifetime_follows_the_expiry_of_the_link(self):
        now = 1_000_000_000
        ttl = c.stream_cache_ttl_seconds(f"https://x.test/v?expire={now + 600}", now=now)
        self.assertAlmostEqual(ttl, 600 - c.STREAM_EXPIRY_SAFETY_SECONDS, delta=1)
        self.assertEqual(c.stream_cache_ttl_seconds(f"https://x.test/v?expire={now + 30}", now=now), 0)
        self.assertEqual(c.stream_cache_ttl_seconds(f"https://x.test/v?expire={now + 10 * 3600}", now=now), c.STREAM_CACHE_MAX_TTL_SECONDS)
        self.assertEqual(c.stream_cache_ttl_seconds(f"https://x.test/expire/{now + 900}/index.m3u8", now=now), 900 - c.STREAM_EXPIRY_SAFETY_SECONDS)
        self.assertEqual(c.stream_cache_ttl_seconds("https://x.test/no-expiry", now=now), c.STREAM_CACHE_FALLBACK_TTL_SECONDS)
        self.assertEqual(c.stream_cache_ttl_seconds(f"https://x.test/v?expire={now + 9000}", live=True, now=now), c.STREAM_CACHE_LIVE_MAX_TTL_SECONDS)

    def test_error_text_is_readable(self):
        error = DownloadError("\x1b[0;31mERROR:\x1b[0m [youtube] abc: Sign in to confirm you\u2019re not a bot")
        message = c.clean_error_message(error)
        self.assertTrue(message.startswith("[youtube] abc"))
        self.assertNotIn("\x1b", message)
        self.assertTrue(c.is_auth_error(message))
        self.assertFalse(c.is_auth_error("Video unavailable"))

    def test_protocols(self):
        self.assertTrue(c.is_hls_protocol("m3u8"))
        self.assertTrue(c.is_hls_protocol("m3u8_native"))
        self.assertFalse(c.is_hls_protocol("https"))
        self.assertFalse(c.is_hls_protocol(None))


class StreamFromInfoTests(TestCase):
    def test_a_normal_video(self):
        stream = c.YtDlpClient.stream_from_info(video_info())
        self.assertEqual(stream["videoId"], "dQw4w9WgXcQ")
        self.assertEqual(stream["format"], "m4a")
        self.assertFalse(stream["is_live"])
        self.assertEqual(stream["http_headers"], {"User-Agent": "UA"})
        self.assertEqual(stream["uploader"], "Artist")

    def test_an_hls_link_says_so(self):
        stream = c.YtDlpClient.stream_from_info(video_info(url=HLS_URL, protocol="m3u8_native"))
        self.assertEqual(stream["format"], "hls")

    def test_a_broadcast_uses_the_cheapest_variant_with_sound(self):
        formats = [
            audio_format("96", protocol="m3u8_native", vcodec="avc1", tbr=5000, ext="mp4"),
            audio_format("94", protocol="m3u8_native", vcodec="avc1", tbr=800, ext="mp4"),
            audio_format("93", protocol="m3u8_native", vcodec="avc1", acodec="none", tbr=100, ext="mp4"),
        ]
        info = video_info(is_live=True, live_status="is_live", url=HLS_URL, protocol="m3u8_native", formats=formats)
        stream = c.YtDlpClient.stream_from_info(info)
        self.assertTrue(stream["is_live"])
        self.assertEqual(stream["format"], "hls")
        self.assertTrue(stream["url"].endswith("/94"))

    def test_an_audio_only_variant_beats_a_cheaper_video_one(self):
        formats = [audio_format("94", protocol="m3u8_native", vcodec="avc1", tbr=300, ext="mp4"),
                   audio_format("audio", protocol="m3u8_native", tbr=130, ext="mp4")]
        self.assertTrue(c.pick_hls_variant(formats)["url"].endswith("/audio"))
        self.assertIsNone(c.pick_hls_variant([audio_format("v", acodec="none", protocol="m3u8_native")]))

    def test_a_broadcast_that_has_not_started_cannot_be_played(self):
        with self.assertRaises(errors.ServiceError):
            c.YtDlpClient.stream_from_info(video_info(live_status="is_upcoming"))

    def test_no_media_link_is_an_error(self):
        info = video_info()
        del info["url"]
        with self.assertRaises(errors.ServiceError):
            c.YtDlpClient.stream_from_info(info)

    def test_a_playlist_result_plays_its_first_video(self):
        stream = c.YtDlpClient.stream_from_info({"_type": "playlist", "entries": [None, video_info("aaaaaaaaaaa")]})
        self.assertEqual(stream["id"], "aaaaaaaaaaa")
        with self.assertRaises(errors.ServiceError):
            c.YtDlpClient.stream_from_info({"_type": "playlist", "entries": []})


class OptionsTests(ClientTestCase):
    def test_the_shared_options(self):
        options = self.client.base_options()
        self.assertEqual(options["ffmpeg_location"], "/opt/ffmpeg")
        self.assertEqual(options["js_runtimes"], {"deno": {"path": "/opt/deno"}})
        self.assertTrue(options["quiet"])
        self.assertNotIn("cookiefile", options)

    def test_without_ffmpeg_or_deno_yt_dlp_is_left_to_search_by_itself(self):
        with patch("bot.services.yt_dlp_client.find_ffmpeg_location", lambda configured="": None), \
                patch("bot.services.yt_dlp_client.find_deno", lambda configured="": None):
            options = self.client.base_options()
        self.assertNotIn("ffmpeg_location", options)
        self.assertNotIn("js_runtimes", options)

    def test_the_configured_ffmpeg_path_is_given_to_the_locator(self):
        seen = []
        with patch("bot.services.yt_dlp_client.find_ffmpeg_location", lambda configured="": seen.append(configured) or "/x"):
            c.YtDlpClient(ffmpeg_path="D:\\Tools\\ffmpeg.exe").base_options()
        self.assertEqual(seen, ["D:\\Tools\\ffmpeg.exe"])

    def test_the_options_are_accepted_by_the_real_yt_dlp(self):
        # catches a misspelled or removed option: the real class is built, nothing is fetched
        options = self.client.base_options()
        options["js_runtimes"] = {"deno": {}}
        options.pop("ffmpeg_location")
        with YoutubeDL(options) as ydl:
            self.assertEqual(ydl.params["format"] if "format" in ydl.params else None, None)


class CookieTests(ClientTestCase):
    def make_cookies(self, directory):
        path = Path(directory) / "cookies.txt"
        path.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tSECRET-VALUE\n", encoding="utf-8")
        return path

    def test_a_private_copy_is_used_and_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            original = self.make_cookies(directory)
            before = (original.read_bytes(), original.stat().st_mtime_ns)
            client = c.YtDlpClient(cookie_file=str(original))
            seen = {}

            def handler(ydl, url, download, process):
                seen["path"] = ydl.params["cookiefile"]
                seen["text"] = Path(ydl.params["cookiefile"]).read_text(encoding="utf-8")
                Path(ydl.params["cookiefile"]).write_text("changed by yt-dlp", encoding="utf-8")  # yt-dlp saves its jar
                return video_info()

            FakeYDL.handler = staticmethod(handler)
            client.resolve(video_id="dQw4w9WgXcQ")
            self.assertNotEqual(os.path.abspath(seen["path"]), str(original))
            self.assertIn("SECRET-VALUE", seen["text"])
            self.assertFalse(os.path.exists(seen["path"]), "the copy must be removed")
            self.assertEqual((original.read_bytes(), original.stat().st_mtime_ns), before, "the user's file is untouched")

    def test_the_copy_is_removed_when_extraction_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            client = c.YtDlpClient(cookie_file=str(self.make_cookies(directory)))
            paths = []

            def handler(ydl, url, download, process):
                paths.append(ydl.params["cookiefile"])
                raise DownloadError("boom")

            FakeYDL.handler = staticmethod(handler)
            with self.assertRaises(errors.ServiceError):
                client.resolve(video_id="dQw4w9WgXcQ")
            self.assertFalse(os.path.exists(paths[0]))

    def test_a_missing_cookie_file_means_no_cookies(self):
        client = c.YtDlpClient(cookie_file="/does/not/exist.txt")
        FakeYDL.handler = staticmethod(lambda ydl, *a: (self.assertNotIn("cookiefile", ydl.params), video_info())[1])
        client.resolve(video_id="dQw4w9WgXcQ")

    def test_a_cookie_file_that_cannot_be_read_does_not_stop_the_request(self):
        with tempfile.TemporaryDirectory() as directory:
            client = c.YtDlpClient(cookie_file=str(self.make_cookies(directory)))
            FakeYDL.handler = staticmethod(lambda ydl, *a: (self.assertNotIn("cookiefile", ydl.params), video_info())[1])
            with patch("bot.services.yt_dlp_client.shutil.copyfile", side_effect=PermissionError("locked")):
                with self.assertLogs(level="WARNING") as logs:
                    client.resolve(video_id="dQw4w9WgXcQ")
            self.assertNotIn("SECRET-VALUE", "\n".join(logs.output))
            self.assertNotIn(directory, "".join(os.listdir(tempfile.gettempdir())))


class ResolveTests(ClientTestCase):
    def test_the_playback_selector_is_used_and_nothing_is_downloaded(self):
        FakeYDL.handler = staticmethod(lambda *a: video_info())
        self.client.resolve(video_id="dQw4w9WgXcQ")
        ydl = FakeYDL.instances[-1]
        self.assertEqual(ydl.params["format"], c.PLAYBACK_FORMAT)
        self.assertTrue(ydl.params["skip_download"])
        self.assertFalse(ydl.download)
        self.assertEqual(ydl.url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_a_link_is_reused_until_it_is_invalidated(self):
        FakeYDL.handler = staticmethod(lambda *a: video_info())
        first = self.client.resolve(video_id="dQw4w9WgXcQ")
        self.client.resolve(video_id="dQw4w9WgXcQ")
        self.client.resolve(url="https://youtu.be/dQw4w9WgXcQ")
        self.assertEqual(len(FakeYDL.instances), 1)
        self.assertGreater(first["cache_expires_at_ms"], time.time() * 1000)
        self.client.invalidate(video_id="dQw4w9WgXcQ")
        self.client.resolve(video_id="dQw4w9WgXcQ")
        self.assertEqual(len(FakeYDL.instances), 2)

    def test_invalidating_by_url_works_too(self):
        FakeYDL.handler = staticmethod(lambda *a: video_info())
        self.client.resolve(url="https://youtu.be/dQw4w9WgXcQ")
        self.client.invalidate(url="https://youtu.be/dQw4w9WgXcQ")
        self.client.resolve(url="https://youtu.be/dQw4w9WgXcQ")
        self.assertEqual(len(FakeYDL.instances), 2)

    def test_an_expired_link_is_never_kept(self):
        past = int(time.time()) - 10
        FakeYDL.handler = staticmethod(lambda *a: video_info(url=f"https://x.test/v?expire={past}"))
        self.client.resolve(video_id="dQw4w9WgXcQ")
        self.client.resolve(video_id="dQw4w9WgXcQ")
        self.assertEqual(len(FakeYDL.instances), 2)

    def test_a_link_that_expires_while_cached_is_asked_for_again(self):
        FakeYDL.handler = staticmethod(lambda *a: video_info())
        self.client.resolve(video_id="dQw4w9WgXcQ")
        with patch("bot.services.yt_dlp_client.time.monotonic", return_value=time.monotonic() + 7 * 3600):
            self.client.resolve(video_id="dQw4w9WgXcQ")
        self.assertEqual(len(FakeYDL.instances), 2)

    def test_the_caller_cannot_change_the_cached_copy(self):
        FakeYDL.handler = staticmethod(lambda *a: video_info())
        self.client.resolve(video_id="dQw4w9WgXcQ")["title"] = "changed"
        self.assertEqual(self.client.resolve(video_id="dQw4w9WgXcQ")["title"], "Song")

    def test_extraction_errors_become_service_errors_with_a_clean_message(self):
        def boom(*a):
            raise DownloadError("ERROR: [youtube] abc: Video unavailable")

        FakeYDL.handler = staticmethod(boom)
        with self.assertRaises(errors.ServiceError) as caught:
            self.client.resolve(video_id="dQw4w9WgXcQ")
        self.assertEqual(str(caught.exception), "[youtube] abc: Video unavailable")

    def test_nothing_to_resolve_is_an_invalid_argument(self):
        with self.assertRaises(errors.InvalidArgumentError):
            self.client.resolve()


class PlaylistTests(ClientTestCase):
    def test_a_channel_is_listed_through_its_videos_and_flat(self):
        FakeYDL.handler = staticmethod(lambda *a: {
            "id": "UCx", "title": "Kompas", "uploader": "KompasTV",
            "entries": [{"id": "aaaaaaaaaaa", "title": "One", "duration": 10}, None,
                        {"id": "Videos", "title": "Tab"}, {"id": "bbbbbbbbbbb", "title": "Two", "channel": "Other"}],
        })
        result = self.client.playlist("https://www.youtube.com/@Kompas")
        ydl = FakeYDL.instances[-1]
        self.assertEqual(ydl.url, "https://www.youtube.com/@Kompas/videos")
        self.assertEqual(ydl.params["extract_flat"], "in_playlist")
        self.assertFalse(ydl.params["noplaylist"])
        self.assertEqual([e["id"] for e in result["entries"]], ["aaaaaaaaaaa", "bbbbbbbbbbb"])
        self.assertEqual(result["entries"][0]["uploader"], "KompasTV")
        self.assertEqual(result["entries"][1]["uploader"], "Other")
        self.assertEqual(result["entries"][0]["webpage_url"], "https://www.youtube.com/watch?v=aaaaaaaaaaa")
        self.assertEqual(result["title"], "Kompas")


class DownloadTests(ClientTestCase):
    def fake_download(self, produce_ext, written=None):
        def handler(ydl, url, download, process):
            template = ydl.params["outtmpl"]["default"]
            path = template.replace("%(ext)s", produce_ext)
            Path(path).write_bytes(b"data")
            if written is not None:
                written.append(path)
            return {"requested_downloads": [{"filepath": path}]}

        FakeYDL.handler = staticmethod(handler)

    def test_an_audio_file_gets_exactly_the_requested_name(self):
        with tempfile.TemporaryDirectory() as directory:
            target = os.path.join(directory, "My song.mp3")
            self.fake_download("mp3")
            result = self.client.download("https://youtu.be/dQw4w9WgXcQ", target)
            self.assertEqual(result, target)
            self.assertEqual(os.listdir(directory), ["My song.mp3"], "no temporary folder or .mp3.mp3 is left")
            ydl = FakeYDL.instances[-1]
            self.assertTrue(ydl.download)
            self.assertEqual(ydl.params["format"], c.AUDIO_DOWNLOAD_FORMAT)
            extract = ydl.params["postprocessors"][0]
            self.assertEqual((extract["key"], extract["preferredcodec"]), ("FFmpegExtractAudio", "mp3"))

    def test_a_video_is_merged_into_mp4(self):
        with tempfile.TemporaryDirectory() as directory:
            target = os.path.join(directory, "Clip.mp4")
            self.fake_download("mp4")
            self.client.download("https://youtu.be/dQw4w9WgXcQ", target, video=True)
            params = FakeYDL.instances[-1].params
            self.assertEqual(params["format"], c.VIDEO_DOWNLOAD_FORMAT)
            self.assertEqual(params["merge_output_format"], "mp4")
            self.assertEqual(os.listdir(directory), ["Clip.mp4"])

    def test_an_existing_file_is_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            target = os.path.join(directory, "a.mp3")
            Path(target).write_bytes(b"old")
            self.fake_download("mp3")
            self.client.download("https://youtu.be/dQw4w9WgXcQ", target)
            self.assertEqual(Path(target).read_bytes(), b"data")

    def test_a_failed_download_leaves_nothing_behind(self):
        with tempfile.TemporaryDirectory() as directory:
            def handler(ydl, *a):
                Path(ydl.params["outtmpl"]["default"].replace("%(ext)s", "webm.part")).write_bytes(b"half")
                raise DownloadError("ERROR: network down")

            FakeYDL.handler = staticmethod(handler)
            with self.assertRaises(errors.ServiceError) as caught:
                self.client.download("https://youtu.be/dQw4w9WgXcQ", os.path.join(directory, "a.mp3"))
            self.assertIn("network down", str(caught.exception))
            self.assertEqual(os.listdir(directory), [])

    def test_no_produced_file_is_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            FakeYDL.handler = staticmethod(lambda *a: {"requested_downloads": []})
            with self.assertRaises(errors.ServiceError):
                self.client.download("https://youtu.be/dQw4w9WgXcQ", os.path.join(directory, "a.mp3"))
            self.assertEqual(os.listdir(directory), [])

    def test_the_codec_follows_the_extension(self):
        self.assertEqual(c.YtDlpClient.download_options("t", "a.m4a", False)["postprocessors"][0]["preferredcodec"], "m4a")
        self.assertEqual(c.YtDlpClient.download_options("t", "a.unknown", False)["postprocessors"][0]["preferredcodec"], "mp3")

    def test_a_path_with_spaces_and_non_ascii_characters_works(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = os.path.join(directory, "my music \u00e9")
            target = os.path.join(folder, "Caf\u00e9 song.mp3")
            self.fake_download("mp3")
            self.client.download("https://youtu.be/dQw4w9WgXcQ", target)
            self.assertTrue(os.path.isfile(target))


class DenoLocatorTests(TestCase):
    def test_a_configured_file_or_folder_is_found(self):
        with tempfile.TemporaryDirectory() as directory:
            name = "deno.exe" if os.name == "nt" else "deno"
            path = Path(directory) / name
            path.write_bytes(b"#!/bin/sh\n")
            path.chmod(0o755)
            self.assertEqual(c.find_deno(str(path)), str(path))
            self.assertEqual(c.find_deno(directory), str(path))

    def test_the_environment_variable_is_read(self):
        with tempfile.TemporaryDirectory() as directory:
            name = "deno.exe" if os.name == "nt" else "deno"
            path = Path(directory) / name
            path.write_bytes(b"#!/bin/sh\n")
            path.chmod(0o755)
            with patch.dict(os.environ, {"TTBOT_DENO_PATH": str(path)}):
                self.assertEqual(c.find_deno(), str(path))

    def test_nothing_found_is_none(self):
        with patch("bot.services.yt_dlp_client.shutil.which", return_value=None), \
                patch("bot.services.yt_dlp_client.app_vars.directory", "/nonexistent"), \
                patch("bot.services.yt_dlp_client.sys.executable", "/nonexistent/python"), \
                patch.dict(os.environ, {"TTBOT_DENO_PATH": ""}):
            self.assertIsNone(c.find_deno())


class LoggerTests(TestCase):
    def test_yt_dlp_messages_go_to_the_log_and_debug_chatter_is_dropped(self):
        log = c._YtDlpLogger()
        with self.assertLogs("bot.services.yt_dlp_client", level="DEBUG") as logs:
            log.debug("[debug] noisy")
            log.debug("[youtube] extracting")
            log.warning("careful")
        text = "\n".join(logs.output)
        self.assertNotIn("noisy", text)
        self.assertIn("extracting", text)
        self.assertIn("careful", text)
