"""``p QUERY`` does not hold the command thread while the media link is resolved."""
import threading
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from bot import errors
from bot.commands import user_commands
from bot.player.playback_worker import MAX_PLAYBACK_WORKERS, PlaybackRequestWorker
from bot.player.enums import State
from tests.player_factory import make_player, make_track
from tests.test_pending_requests import make_processor, make_user


class ResolvingTrack:
    """A dynamic track: reading ``url`` is the slow yt-dlp step."""

    def __init__(self, name, release=None, error=None):
        self.name = name
        self._name = name
        self.service = "yt"
        self.extra_info = {"videoId": name}
        self.release = release  # an Event the resolve waits for (None: no wait)
        self.error = error
        self.resolving = threading.Event()
        self.resolved = 0

    @property
    def url(self):
        self.resolving.set()
        if self.release is not None:
            assert self.release.wait(10), "the test never released the resolve"
        if self.error is not None:
            raise self.error
        self.resolved += 1
        return f"https://media.test/{self.name}"


def wait_for(condition, seconds=5.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return False


class Fixture(TestCase):
    channel_messages = True

    def setUp(self):
        self.player = make_player(count=1)  # "Old Song" is playing
        self.player.track.name = "Old Song"
        self.old_track = self.player.track
        self.player.playback_worker = PlaybackRequestWorker(self.player)
        self.addCleanup(self.player.playback_worker.close)
        self.processor = make_processor()
        for name in ("bot", "cache", "cache_manager", "config_manager", "module_manager",
                     "service_manager", "task_processor"):
            setattr(self.processor, name, Mock())
        self.processor.player = self.player
        self.processor.config = SimpleNamespace(
            general=SimpleNamespace(search_results_mode=False, send_channel_messages=self.channel_messages)
        )
        self.processor.search_results_count = 1
        self.processor.pending_search_results = {}
        self.sent = []
        self.processor.ttclient = SimpleNamespace(
            send_message=lambda text, *args, **kwargs: self.sent.append((text, args, kwargs))
        )
        self.command = user_commands.PlayPauseCommand(self.processor)
        self.command.send_message_async = lambda *args, **kwargs: self.sent.append(("async", args, kwargs))
        self.user_a = make_user(1, "alice")
        self.user_b = make_user(2, "bob")

    def search_returns(self, *tracks):
        results = list(tracks)
        self.command.search_tracks = lambda query, limit=None: results
        self.command._last_search_started_at = time.perf_counter()
        self.command._last_search_query = "q"

    def messages_to(self, user):
        return [text for text, args, kwargs in self.sent if args and args[0] is user]

    def p(self, query, user=None):
        return self.command(query, user or self.user_a)


class AsyncPlayTests(Fixture):
    def test_one_command_replies_at_once_and_the_track_is_played_by_the_worker(self):
        track = ResolvingTrack("new")
        self.search_returns(track)
        reply = self.p("new song")
        self.assertEqual(reply, "Preparing playback...")
        self.assertTrue(wait_for(lambda: self.player._play.called))
        self.player._play.assert_called_once_with("https://media.test/new")
        self.assertIs(self.player.track, track)
        self.assertEqual(self.player.state, State.Playing)
        self.assertTrue(wait_for(lambda: any("Playing new" in text for text in self.messages_to(self.user_a))))
        self.assertTrue(any("requested new song" in text for text, args, kwargs in self.sent if kwargs.get("type") == 2))

    def test_the_command_thread_does_not_wait_for_the_resolve(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.search_returns(ResolvingTrack("slow", release))
        started = time.time()
        reply = self.p("slow")
        self.assertLess(time.time() - started, 1.0)
        self.assertEqual(reply, "Preparing playback...")
        self.assertFalse(self.player._play.called)

    def test_the_old_song_keeps_playing_until_the_new_one_is_ready(self):
        release = threading.Event()
        self.addCleanup(release.set)
        new = ResolvingTrack("new", release)
        self.search_returns(new)
        self.p("new")
        self.assertTrue(new.resolving.wait(5))
        # the resolve is running: nothing of the player has changed
        self.assertIs(self.player.track, self.old_track)
        self.assertEqual(self.player.track_list, [self.old_track])
        self.assertEqual(self.player.state, State.Playing)
        self.player._play.assert_not_called()
        release.set()
        self.assertTrue(wait_for(lambda: self.player._play.called))
        self.assertIs(self.player.track, new)

    def test_a_failed_resolve_tells_the_user_and_changes_nothing(self):
        self.search_returns(ResolvingTrack("bad", error=errors.ServiceError("Sign in to confirm")))
        self.p("bad")
        self.assertTrue(wait_for(lambda: self.messages_to(self.user_a)))
        self.assertEqual(self.messages_to(self.user_a), ["The selected service is currently unavailable"])
        self.assertIs(self.player.track, self.old_track)
        self.player._play.assert_not_called()

    def test_an_unexpected_error_is_reported_with_its_text(self):
        self.search_returns(ResolvingTrack("bad", error=RuntimeError("boom")))
        self.p("bad")
        self.assertTrue(wait_for(lambda: self.messages_to(self.user_a)))
        self.assertEqual(self.messages_to(self.user_a), ["Error: boom"])

    def test_an_error_without_text_is_not_an_empty_message(self):
        self.search_returns(ResolvingTrack("bad", error=RuntimeError()))
        self.p("bad")
        self.assertTrue(wait_for(lambda: self.messages_to(self.user_a)))
        self.assertEqual(self.messages_to(self.user_a), ["Error: RuntimeError"])

    def test_nothing_found_is_answered_without_a_request(self):
        self.search_returns()
        self.assertEqual(self.p("zzz"), "Nothing is found for your query")
        self.assertEqual(self.player._request_generation, 0)

    def test_search_results_mode_is_unchanged(self):
        self.processor.config.general.search_results_mode = True
        self.search_returns(ResolvingTrack("one"), ResolvingTrack("two"))
        reply = self.p("x")
        self.assertIn("Search results:", reply)
        self.assertIn("1: ", reply)
        self.assertEqual(len(self.processor.pending_search_results[1]), 2)
        self.assertEqual(self.player._request_generation, 0)  # no playback request was made
        self.player._play.assert_not_called()

    def test_p_without_a_query_still_pauses_and_resumes(self):
        self.player.pause = Mock()
        self.p("")
        self.player.pause.assert_called_once_with()


class RapidCommandsTests(Fixture):
    def test_the_slower_first_request_never_replaces_the_second(self):
        release_first = threading.Event()
        self.addCleanup(release_first.set)
        first = ResolvingTrack("first", release_first)
        second = ResolvingTrack("second")
        self.search_returns(first)
        self.p("first")
        self.assertTrue(first.resolving.wait(5))
        self.search_returns(second)
        self.p("second")
        self.assertTrue(wait_for(lambda: self.player._play.called))
        self.assertIs(self.player.track, second)
        release_first.set()  # the first one finishes late
        self.assertTrue(wait_for(lambda: first.resolved == 1))
        time.sleep(0.2)
        self.player._play.assert_called_once_with("https://media.test/second")
        self.assertIs(self.player.track, second)
        self.assertEqual(self.player.track_list, [second])

    def test_a_stale_request_is_dropped_without_a_message_even_if_it_fails(self):
        release_first = threading.Event()
        self.addCleanup(release_first.set)
        first = ResolvingTrack("first", release_first, error=errors.ServiceError("late failure"))
        self.search_returns(first)
        self.p("first", self.user_a)
        self.assertTrue(first.resolving.wait(5))
        self.search_returns(ResolvingTrack("second"))
        self.p("second", self.user_b)
        self.assertTrue(wait_for(lambda: self.player._play.called))
        release_first.set()
        time.sleep(0.3)
        self.assertEqual(self.messages_to(self.user_a), [])  # nothing about the dead request
        self.assertTrue(any("Playing second" in text for text in self.messages_to(self.user_b)))

    def test_a_failing_second_request_reports_to_the_user_who_sent_it(self):
        release_first = threading.Event()
        self.addCleanup(release_first.set)
        first = ResolvingTrack("first", release_first)
        self.search_returns(first)
        self.p("first", self.user_a)
        self.assertTrue(first.resolving.wait(5))
        self.search_returns(ResolvingTrack("second", error=errors.ServiceError("down")))
        self.p("second", self.user_b)
        self.assertTrue(wait_for(lambda: self.messages_to(self.user_b)))
        self.assertEqual(self.messages_to(self.user_b), ["The selected service is currently unavailable"])
        release_first.set()
        time.sleep(0.3)
        # the first one is stale too: it must not play after the second was the newest request
        self.player._play.assert_not_called()
        self.assertEqual(self.messages_to(self.user_a), [])
        self.assertIs(self.player.track, self.old_track)

    def test_three_commands_only_the_last_one_plays(self):
        releases = [threading.Event() for _ in range(3)]
        for release in releases:
            self.addCleanup(release.set)
        tracks = [ResolvingTrack(f"t{i}", releases[i]) for i in range(3)]
        for track in tracks:
            self.search_returns(track)
            self.p(track.name)
            self.assertTrue(track.resolving.wait(5))
        for release in reversed(releases):
            release.set()
        self.assertTrue(wait_for(lambda: self.player._play.called))
        time.sleep(0.3)
        self.player._play.assert_called_once_with("https://media.test/t2")

    def test_a_request_that_waits_in_the_queue_is_dropped_before_it_resolves(self):
        gates = [threading.Event() for _ in range(MAX_PLAYBACK_WORKERS)]
        for gate in gates:
            self.addCleanup(gate.set)
        blockers = [ResolvingTrack(f"b{i}", gates[i]) for i in range(MAX_PLAYBACK_WORKERS)]
        for track in blockers:
            self.search_returns(track)
            self.p(track.name)
            self.assertTrue(track.resolving.wait(5))
        waiting = ResolvingTrack("waiting")
        self.search_returns(waiting)
        self.p("waiting")            # no free worker: it waits in the queue
        newest = ResolvingTrack("newest")
        self.search_returns(newest)
        self.p("newest")
        for gate in gates:
            gate.set()
        self.assertTrue(wait_for(lambda: self.player._play.called))
        time.sleep(0.3)
        self.assertEqual(waiting.resolved, 0)  # replaced before a worker took it: never resolved
        self.player._play.assert_called_once_with("https://media.test/newest")


class WorkerLimitsTests(Fixture):
    def test_the_number_of_worker_threads_is_bounded(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        for i in range(12):
            self.search_returns(ResolvingTrack(f"t{i}", gate))
            self.p(f"t{i}")
        time.sleep(0.2)
        workers = [t for t in threading.enumerate() if t.name.startswith("PlaybackWorker")]
        self.assertLessEqual(len(workers), MAX_PLAYBACK_WORKERS)
        gate.set()

    def test_a_direct_play_makes_a_pending_request_stale(self):
        release = threading.Event()
        self.addCleanup(release.set)
        pending = ResolvingTrack("pending", release)
        self.search_returns(pending)
        self.p("pending")
        self.assertTrue(pending.resolving.wait(5))
        direct = [make_track("direct")]
        self.player.play(direct)
        release.set()
        time.sleep(0.3)
        self.assertEqual(self.player.track_list, direct)

    def test_stop_makes_a_pending_request_stale(self):
        release = threading.Event()
        self.addCleanup(release.set)
        pending = ResolvingTrack("pending", release)
        self.search_returns(pending)
        self.p("pending")
        self.assertTrue(pending.resolving.wait(5))
        self.player._engine.stop = Mock()
        self.player.stop()
        release.set()
        time.sleep(0.3)
        self.player._play.assert_not_called()
        self.assertEqual(self.player.track_list, [])

    def test_no_worker_runs_after_close(self):
        self.player.close_playback_worker()
        self.search_returns(ResolvingTrack("late"))
        reply = self.p("late")
        self.assertTrue(reply.startswith("Error: "))
        time.sleep(0.1)
        self.player._play.assert_not_called()
        alive = [t for t in threading.enumerate() if t.name.startswith("PlaybackWorker") and t.is_alive()]
        self.assertEqual(alive, [])

    def test_a_resolve_that_ends_after_close_is_discarded(self):
        release = threading.Event()
        self.addCleanup(release.set)
        track = ResolvingTrack("inflight", release)
        self.search_returns(track)
        self.p("inflight")
        self.assertTrue(track.resolving.wait(5))
        self.player.close_playback_worker()
        release.set()
        time.sleep(0.3)
        self.player._play.assert_not_called()
        self.assertEqual(self.messages_to(self.user_a), [])

    def test_a_failing_callback_does_not_kill_the_worker(self):
        def explode(request):
            raise RuntimeError("callback bug")

        first = ResolvingTrack("a")
        self.player.playback_worker.submit([first], on_committed=explode)
        self.assertTrue(wait_for(lambda: self.player._play.call_count == 1))
        self.search_returns(ResolvingTrack("b"))
        self.p("b")
        self.assertTrue(wait_for(lambda: self.player._play.call_count == 2))


class PhaseLogTests(Fixture):
    def test_the_phases_are_logged_in_order_with_consistent_names(self):
        self.search_returns(ResolvingTrack("new"))
        with self.assertLogs(level="INFO") as logs:
            self.p("new")
            self.assertTrue(wait_for(lambda: self.player._play.called))
            self.assertTrue(wait_for(lambda: any("playback_commit" in line for line in logs.output)))
        text = "\n".join(logs.output)
        phases = ["playback_request_accepted", "playback_worker_started", "playback_resolve_started",
                  "playback_resolve_completed", "playback_commit"]
        positions = [text.index(phase) for phase in phases]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("[PlaybackTiming] playback_request_accepted request=1", text)

    def test_stale_and_failed_phases_are_logged(self):
        release = threading.Event()
        self.addCleanup(release.set)
        first = ResolvingTrack("first", release)
        with self.assertLogs(level="INFO") as logs:
            self.search_returns(first)
            self.p("first")
            self.assertTrue(first.resolving.wait(5))
            self.search_returns(ResolvingTrack("second", error=errors.ServiceError("down")))
            self.p("second")
            self.assertTrue(wait_for(lambda: any("playback_failed" in line for line in logs.output)))
            release.set()
            self.assertTrue(wait_for(lambda: any("playback_stale_discarded" in line for line in logs.output)))
        text = "\n".join(logs.output)
        self.assertIn("playback_failed", text)
        self.assertIn("playback_stale_discarded", text)
