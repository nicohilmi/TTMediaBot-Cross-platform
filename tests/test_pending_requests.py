"""dlp / ads wait for ONE follow-up message: cancel with /c or c, expire after 120 s."""
import threading
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from bot import app_vars
from bot.commands import PENDING_TTL_SECONDS, CommandProcessor
from bot.commands.command import PENDING_ADS, PENDING_DLP
from bot.commands import user_commands
from bot.TeamTalk.structs import UserType


def make_user(user_id=1, name="alice"):
    return SimpleNamespace(
        id=user_id, username=name, nickname=name, is_admin=True, type=UserType.Admin,
        client_name="TT", is_banned=False, channel=SimpleNamespace(id=5),
    )


def make_processor():
    processor = object.__new__(CommandProcessor)
    processor._pending_lock = threading.Lock()
    processor.pending_requests = {}
    processor.calls = []
    processor.ttclient = SimpleNamespace(send_message=Mock(), channel=SimpleNamespace(id=5))
    processor.translator = SimpleNamespace(translate=lambda text: text)
    processor.config = SimpleNamespace(general=SimpleNamespace(blocked_commands=[]))
    processor.locked = False
    processor.bot = SimpleNamespace(ai_manager=SimpleNamespace(is_chatting=lambda user: False))

    def recording(name):
        class Recorder:
            def __init__(self, command_processor):
                self.help = name

            def __call__(self, arg, user):
                processor.calls.append((name, arg, user.id))
                return None

        return Recorder

    processor.commands_dict = {name: recording(name) for name in ("dlp", "ads", "c", "n", "v", "p")}
    processor.admin_commands_dict = {}
    return processor


def message(text, user=None):
    return SimpleNamespace(user=user or make_user(), text=text)


class PendingRequestTests(TestCase):
    def setUp(self):
        self.processor = make_processor()

    def ask(self, kind, user_id=1, now=None):
        self.processor.set_pending(user_id, kind, now=now)

    def test_dlp_asks_for_a_link_and_then_receives_it(self):
        self.ask(PENDING_DLP)
        self.processor._run(message("https://www.youtube.com/playlist?list=PL1"))
        self.assertEqual(self.processor.calls, [("dlp", "https://www.youtube.com/playlist?list=PL1", 1)])
        self.assertEqual(self.processor.pending_requests, {})

    def test_the_request_answers_one_message_only(self):
        self.ask(PENDING_DLP)
        self.processor._run(message("https://x.test/a"))
        self.processor._run(message("n"))
        self.assertEqual([call[0] for call in self.processor.calls], ["dlp", "n"])

    def test_dlp_is_cancelled_by_slash_c(self):
        self.ask(PENDING_DLP)
        self.processor._run(message("/c"))
        self.assertEqual(self.processor.calls, [])
        self.assertEqual(self.processor.pending_requests, {})
        self.processor.ttclient.send_message.assert_called_once()
        self.assertEqual(self.processor.ttclient.send_message.call_args.args[0], "Cancelled.")

    def test_dlp_is_cancelled_by_a_plain_c_while_pending(self):
        self.ask(PENDING_DLP)
        self.processor._run(message("c"))
        self.assertEqual(self.processor.calls, [])  # not the "select track" command
        self.assertEqual(self.processor.pending_requests, {})

    def test_c_without_a_pending_request_is_still_the_select_track_command(self):
        self.processor._run(message("c 3"))
        self.assertEqual(self.processor.calls, [("c", "3", 1)])
        self.processor._run(message("/c"))
        self.assertEqual(self.processor.calls[-1][0], "c")

    def test_dlp_expires_after_120_seconds(self):
        self.ask(PENDING_DLP, now=1000.0)
        self.assertIsNone(self.processor.take_pending(1, "https://x.test/a", now=1000.0 + PENDING_TTL_SECONDS + 1))
        self.assertEqual(self.processor.pending_requests, {})

    def test_just_inside_the_time_limit_it_still_answers(self):
        self.ask(PENDING_DLP, now=1000.0)
        taken = self.processor.take_pending(1, "https://x.test/a", now=1000.0 + PENDING_TTL_SECONDS - 1)
        self.assertEqual(taken[0].kind, PENDING_DLP)
        self.assertFalse(taken[1])

    def run_late(self, text, user=None):
        """Handle ``text`` 10 000 s (on the monotonic clock) after the request was made at 0."""
        with patch("bot.commands.time.monotonic", return_value=10_000.0):
            self.processor._run(message(text, user))

    def test_a_message_after_expiration_is_a_command_not_a_url(self):
        self.ask(PENDING_DLP, now=0.0)
        self.run_late("N")
        self.assertEqual(self.processor.calls, [("n", "", 1)])

    def test_expired_dlp_does_not_swallow_a_cancel_word_either(self):
        self.ask(PENDING_DLP, now=0.0)
        self.run_late("/c")
        self.assertEqual([call[0] for call in self.processor.calls], ["c"])
        self.processor.ttclient.send_message.assert_not_called()

    def test_ads_option_one_and_two_reach_the_command(self):
        for option in ("1", "2"):
            with self.subTest(option=option):
                self.processor.calls.clear()
                self.ask(PENDING_ADS)
                self.processor._run(message(option))
                self.assertEqual(self.processor.calls, [("ads", option, 1)])

    def test_ads_can_be_cancelled(self):
        for word in ("/c", "c", "C"):
            with self.subTest(word=word):
                self.processor.calls.clear()
                self.ask(PENDING_ADS)
                self.processor._run(message(word))
                self.assertEqual(self.processor.calls, [])

    def test_ads_expires(self):
        self.ask(PENDING_ADS, now=0.0)
        self.run_late("1")
        self.assertEqual(self.processor.calls, [])  # "1" is not a command: the usual answer, not "ads 1"
        self.assertEqual(self.processor.pending_requests, {})

    def test_the_request_of_one_user_is_not_taken_by_another(self):
        self.ask(PENDING_DLP, user_id=1)
        self.processor._run(message("n", make_user(2, "bob")))
        self.assertEqual(self.processor.calls, [("n", "", 2)])
        self.assertIn(1, self.processor.pending_requests)
        self.processor._run(message("https://x.test/a", make_user(1)))
        self.assertEqual(self.processor.calls[-1], ("dlp", "https://x.test/a", 1))

    def test_two_users_with_different_requests_keep_their_own_kind(self):
        self.ask(PENDING_DLP, user_id=1)
        self.ask(PENDING_ADS, user_id=2)
        self.processor._run(message("1", make_user(2, "bob")))
        self.processor._run(message("https://x.test/p", make_user(1)))
        self.assertEqual(sorted(self.processor.calls), [("ads", "1", 2), ("dlp", "https://x.test/p", 1)])

    def test_concurrent_messages_take_a_request_exactly_once(self):
        self.ask(PENDING_DLP)
        results = []
        threads = [
            threading.Thread(target=lambda: results.append(self.processor.take_pending(1, "https://x.test/a")))
            for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(len([r for r in results if r is not None]), 1)


class CommandsSetThePendingRequestTests(TestCase):
    def make_command(self, cls):
        processor = make_processor()
        names = (
            "bot cache cache_manager config config_manager module_manager player service_manager "
            "task_processor ttclient translator"
        ).split()
        for name in names:
            if not hasattr(processor, name):
                setattr(processor, name, Mock())
        processor.download_links = {1: ["https://x.test/a"]}
        processor.module_manager = SimpleNamespace(playlist_uploader=SimpleNamespace(get_status=lambda uid: ""))
        return cls(processor), processor

    def test_dlp_without_an_argument_waits_for_a_link(self):
        command, processor = self.make_command(user_commands.DownloadPlaylistCommand)
        command("", make_user())
        self.assertEqual(processor.pending_requests[1].kind, PENDING_DLP)

    def test_ads_without_an_argument_waits_for_the_option(self):
        command, processor = self.make_command(user_commands.DownloadListCommand)
        command("", make_user())
        self.assertEqual(processor.pending_requests[1].kind, PENDING_ADS)
        self.assertEqual(processor.pending_requests[1].user_id, 1)

    def test_the_old_boolean_state_is_gone(self):
        self.assertFalse(hasattr(CommandProcessor, "pending_playlist_download"))
