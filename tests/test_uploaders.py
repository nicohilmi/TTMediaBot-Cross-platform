"""Download file names carry the right extension, also for a dynamic track that is resolved only
when it is downloaded (ldd, ads, dlp), and a failed resolve is reported to the user."""
import builtins
import os
import queue
import tempfile
import zipfile
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from bot import errors
from bot.commands import user_commands
from bot.modules.playlist_uploader import PlaylistUploader
from bot.modules.uploader import Uploader
from bot.player.enums import TrackType
from bot.player.track import Track
from tests.test_pending_requests import make_processor, make_user


class FakeService:
    """Resolves a dynamic track the way the real services do (format "mp3") and writes the file
    that ``download`` was asked for."""

    def __init__(self, name, fail=False):
        self.name = name
        self.fail = fail
        self.get_calls = 0
        self.downloads = []

    def get(self, url, extra_info=None, process=False):
        self.get_calls += 1
        if self.fail:
            raise errors.ServiceError("Sign in to confirm you're not a bot")
        video_id = (extra_info or {}).get("videoId", "abc")
        title = "Real Title - Artist" if video_id == "abc" else f"Real Title - Artist {video_id}"
        return [Track(service=self.name, url="https://rr1.googlevideo.com/videoplayback?x=1",
                      name=title, format="mp3", type=TrackType.Default)]

    def download(self, track, file_path, video=False):
        self.downloads.append((file_path, video))
        with open(file_path, "wb") as handle:
            handle.write(b"audio")


def dynamic(service, name="", video_id="abc"):
    return Track(service=service, url=f"https://www.youtube.com/watch?v={video_id}", name=name,
                 type=TrackType.Dynamic, extra_info={"videoId": video_id})


class TrackDownloadTests(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.services = {"yt": FakeService("yt"), "ytm": FakeService("ytm"), "other": FakeService("other")}
        patcher = patch.dict(builtins.__dict__, {"get_service_by_name": lambda name: self.services[name]})
        patcher.start()
        self.addCleanup(patcher.stop)

    def download(self, track, **kwargs):
        path = track.download(self.directory.name, **kwargs)
        self.assertTrue(os.path.isfile(path))
        return os.path.basename(path)

    def test_a_dynamic_yt_track_gets_its_extension_after_it_is_resolved(self):
        track = dynamic("yt")
        self.assertEqual(track.format, "")  # not known before the resolve
        self.assertEqual(self.download(track), "Real Title - Artist.mp3")

    def test_a_dynamic_ytm_track_gets_its_extension_too(self):
        self.assertEqual(self.download(dynamic("ytm")), "Real Title - Artist.mp3")

    def test_the_resolve_happens_once_and_is_cached(self):
        track = dynamic("yt")
        self.download(track)
        self.download(track)
        self.assertEqual(self.services["yt"].get_calls, 1)

    def test_a_default_track_keeps_its_format(self):
        track = Track(service="other", url="https://x.test/a.flac", name="Song", format="flac", type=TrackType.Default)
        self.assertEqual(self.download(track), "Song.flac")
        self.assertEqual(self.services["other"].get_calls, 0)

    def test_a_format_with_a_leading_dot_does_not_make_a_double_dot(self):
        track = Track(service="other", url="/music/a.mp3", name="Song", format=".mp3", type=TrackType.Local)
        self.assertEqual(self.download(track), "Song.mp3")

    def test_a_track_without_format_takes_the_extension_of_its_link_or_mp3(self):
        by_link = Track(service="other", url="https://x.test/dir/a.ogg?token=1", name="A", type=TrackType.Default)
        self.assertEqual(self.download(by_link), "A.ogg")
        nothing = Track(service="other", url="https://x.test/stream", name="B", type=TrackType.Default)
        self.assertEqual(self.download(nothing), "B.mp3")

    def test_video_downloads_are_mp4(self):
        track = dynamic("yt")
        name = self.download(track, video=True)
        self.assertEqual(name, "Real Title - Artist.mp4")
        self.assertTrue(self.services["yt"].downloads[-1][1])

    def test_a_file_is_never_made_without_an_extension(self):
        for track in (dynamic("yt"), dynamic("ytm"),
                      Track(service="other", url="https://x.test/s", name="N", type=TrackType.Default)):
            name = self.download(track)
            self.assertTrue(os.path.splitext(name)[1], name)

    def test_a_failed_resolve_raises_before_any_file_is_made(self):
        self.services["yt"].fail = True
        with self.assertRaises(errors.ServiceError):
            dynamic("yt").download(self.directory.name)
        self.assertEqual(os.listdir(self.directory.name), [])
        self.assertEqual(self.services["yt"].downloads, [])


def make_uploader(services):
    uploader = object.__new__(Uploader)
    uploader.config = SimpleNamespace(general=SimpleNamespace(delete_uploaded_files_after=0))
    sent = []
    uploaded = queue.Queue()

    def send_file(channel_id, path):
        sent.append(os.path.basename(path))
        uploaded.put(SimpleNamespace(name=os.path.basename(path), channel=SimpleNamespace(id=channel_id), id=7))
        return 1

    uploader.ttclient = SimpleNamespace(
        channel=SimpleNamespace(id=5), send_file=send_file, send_message=Mock(),
        uploaded_files_queue=uploaded, errors_queue=queue.Queue(),
    )
    uploader.translator = SimpleNamespace(translate=lambda text: text)
    return uploader, sent


class UploaderTests(TestCase):
    def setUp(self):
        self.services = {"yt": FakeService("yt"), "ytm": FakeService("ytm")}
        patcher = patch.dict(builtins.__dict__, {"get_service_by_name": lambda name: self.services[name]})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user = make_user()

    def test_a_dynamic_track_is_uploaded_with_its_extension(self):
        for service in ("yt", "ytm"):
            with self.subTest(service=service):
                uploader, sent = make_uploader(self.services)
                uploader.run(dynamic(service), self.user)
                self.assertEqual(sent, ["Real Title - Artist.mp3"])

    def test_video_upload_is_mp4(self):
        uploader, sent = make_uploader(self.services)
        uploader.run(dynamic("yt"), self.user, video=True)
        self.assertEqual(sent, ["Real Title - Artist.mp4"])

    def test_a_failed_resolve_tells_the_user_and_uploads_nothing(self):
        self.services["yt"].fail = True
        uploader, sent = make_uploader(self.services)
        uploader.run(dynamic("yt"), self.user)
        self.assertEqual(sent, [])
        text = uploader.ttclient.send_message.call_args.args[0]
        self.assertTrue(text.startswith("Error: "))
        self.assertIn("Sign in to confirm", text)
        self.assertIs(uploader.ttclient.send_message.call_args.args[1], self.user)

    def test_an_error_without_text_is_never_an_empty_message(self):
        self.services["yt"].get = Mock(side_effect=errors.ServiceError(""))
        uploader, sent = make_uploader(self.services)
        uploader.run(dynamic("yt"), self.user)
        self.assertNotEqual(uploader.ttclient.send_message.call_args.args[0].strip(), "Error:")


class CommandFlowTests(TestCase):
    """ldd and ads option 1 hand tracks[0] of the streamer to the uploader."""

    def setUp(self):
        self.services = {"yt": FakeService("yt"), "ytm": FakeService("ytm")}
        patcher = patch.dict(builtins.__dict__, {"get_service_by_name": lambda name: self.services[name]})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.uploader, self.sent = make_uploader(self.services)

    def command(self, cls):
        processor = make_processor()
        for name in ("bot", "cache", "cache_manager", "config_manager", "player", "service_manager", "task_processor"):
            setattr(processor, name, Mock())
        processor.ttclient = self.uploader.ttclient
        processor.module_manager = SimpleNamespace(
            streamer=SimpleNamespace(get=lambda url, is_admin: [dynamic("yt")]),
            uploader=self.uploader,
        )
        processor.download_links = {}
        processor.adsc_enabled = False
        return cls(processor)

    def test_ldd_uploads_a_dynamic_youtube_track_with_the_right_extension(self):
        command = self.command(user_commands.DownloadDirectCommand)
        command._process("https://www.youtube.com/watch?v=abc", make_user())
        self.assertEqual(self.sent, ["Real Title - Artist.mp3"])

    def test_ads_option_1_uploads_each_link_with_the_right_extension(self):
        command = self.command(user_commands.DownloadListCommand)
        command._process_normal(["https://www.youtube.com/watch?v=abc", "https://youtu.be/abc"], make_user())
        self.assertEqual(self.sent, ["Real Title - Artist.mp3"] * 2)

    def test_ads_option_1_reports_a_failed_link_and_goes_on(self):
        self.services["yt"].fail = True
        command = self.command(user_commands.DownloadListCommand)
        command._process_normal(["https://www.youtube.com/watch?v=abc"], make_user())
        self.assertEqual(self.sent, [])
        self.assertTrue(self.uploader.ttclient.send_message.called)


class PlaylistUploaderTests(TestCase):
    def setUp(self):
        self.services = {"yt": FakeService("yt"), "ytm": FakeService("ytm")}
        patcher = patch.dict(builtins.__dict__, {"get_service_by_name": lambda name: self.services[name]})
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self):
        uploader = object.__new__(PlaylistUploader)
        base, sent = make_uploader(self.services)
        zips = {}

        def send_file(channel_id, path):
            with zipfile.ZipFile(path) as archive:
                zips[os.path.basename(path)] = archive.namelist()
            sent.append(os.path.basename(path))
            base.ttclient.uploaded_files_queue.put(SimpleNamespace(name=os.path.basename(path)))
            return 1

        base.ttclient.send_file = send_file
        uploader.bot = SimpleNamespace()
        uploader.config = base.config
        uploader.ttclient = base.ttclient
        uploader.translator = base.translator
        uploader.current_status = {}
        return uploader, sent, zips

    def test_a_playlist_zip_holds_files_with_extensions(self):
        uploader, sent, zips = self.make()
        tracks = [dynamic("yt"), dynamic("ytm", video_id="def")]
        uploader.run(tracks, make_user(), "My Playlist")
        self.assertEqual(sent, ["My Playlist.zip"])
        names = zips["My Playlist.zip"]
        self.assertEqual(len(names), 2)
        for name in names:
            self.assertTrue(name.endswith(".mp3"), name)

    def test_tracks_that_fail_to_resolve_are_skipped_and_the_rest_is_zipped(self):
        uploader, sent, zips = self.make()
        self.services["ytm"].fail = True
        uploader.run([dynamic("yt"), dynamic("ytm", video_id="def")], make_user(), "Mixed")
        self.assertEqual(len(zips["Mixed.zip"]), 1)

    def test_when_nothing_can_be_downloaded_the_user_is_told(self):
        uploader, sent, zips = self.make()
        self.services["yt"].fail = True
        uploader.run([dynamic("yt")], make_user(), "Broken")
        self.assertEqual(sent, [])
        texts = [call.args[0] for call in uploader.ttclient.send_message.call_args_list]
        self.assertTrue(any("Failed to download any tracks" in text for text in texts))
