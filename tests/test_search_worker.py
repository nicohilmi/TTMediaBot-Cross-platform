"""Ordinary YouTube search runs on ONE persistent event loop / session (py-yt-search 0.8.2 binds
its shared aiohttp session to the loop that created it)."""
import asyncio
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from bot import errors
from bot.services import youtube_search as ys
from tests.test_youtube_search import video


class FakeSession:
    created = 0

    def __init__(self, loop):
        self.loop = loop
        self.closed = False


class FakePyYt:
    """Stands in for py_yt: like the real get_session(), one session per running loop."""

    session = None
    sessions_created = 0
    loops = []
    threads = []
    close_calls = []
    error_for = set()
    delay = 0.0
    result = {"result": [video()]}
    active = 0
    max_active = 0

    class VideosSearch:
        def __init__(self, query, limit=20, **kwargs):
            self.query = query

        async def next(self):
            loop = asyncio.get_running_loop()
            FakePyYt.loops.append(loop)
            FakePyYt.threads.append(threading.current_thread())
            session = FakePyYt.session
            if session is None or session.closed or session.loop is not loop:
                FakePyYt.session = FakeSession(loop)
                FakePyYt.sessions_created += 1
            FakePyYt.active += 1
            FakePyYt.max_active = max(FakePyYt.max_active, FakePyYt.active)
            try:
                if FakePyYt.delay:
                    await asyncio.sleep(FakePyYt.delay)
                if self.query in FakePyYt.error_for:
                    raise OSError(f"boom for {self.query}")
                return FakePyYt.result
            finally:
                FakePyYt.active -= 1

    @staticmethod
    async def close_session():
        FakePyYt.close_calls.append(asyncio.get_running_loop())
        if FakePyYt.session is not None:
            FakePyYt.session.closed = True
            FakePyYt.session = None


def reset():
    FakePyYt.session = None
    FakePyYt.sessions_created = 0
    FakePyYt.loops = []
    FakePyYt.threads = []
    FakePyYt.close_calls = []
    FakePyYt.error_for = set()
    FakePyYt.delay = 0.0
    FakePyYt.result = {"result": [video()]}
    FakePyYt.active = FakePyYt.max_active = 0


class SearchWorkerTests(TestCase):
    def setUp(self):
        reset()
        module = type("M", (), {"VideosSearch": FakePyYt.VideosSearch, "close_session": staticmethod(FakePyYt.close_session)})
        patcher = patch.dict("sys.modules", {"py_yt": module})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.worker = ys._SearchWorker("TestSearchWorker")
        worker_patcher = patch.object(ys, "_worker", self.worker)
        worker_patcher.start()
        self.addCleanup(worker_patcher.stop)
        self.addCleanup(self.worker.shutdown)

    def test_nothing_runs_until_the_first_search(self):
        self.assertIsNone(self.worker.thread)
        self.assertIsNone(self.worker.loop)

    def test_two_searches_in_a_row_use_the_same_loop_thread_and_session(self):
        ys.search_videos("a", 1)
        ys.search_videos("b", 1)
        self.assertIs(FakePyYt.loops[0], FakePyYt.loops[1])
        self.assertIs(FakePyYt.threads[0], FakePyYt.threads[1])
        self.assertIsNot(FakePyYt.threads[0], threading.current_thread())
        self.assertEqual(FakePyYt.sessions_created, 1)
        self.assertEqual(self.worker.loops_created, 1)
        self.assertEqual(FakePyYt.close_calls, [])  # kept between searches

    def test_the_search_runs_on_the_worker_loop_not_on_the_callers_thread(self):
        ys.search_videos("a", 1)
        self.assertIs(FakePyYt.loops[0], self.worker.loop)
        self.assertEqual(FakePyYt.threads[0].name, "TestSearchWorker")

    def test_parallel_searches_are_safe_and_share_one_session(self):
        FakePyYt.delay = 0.05
        results, failures = [], []

        def search(query):
            try:
                results.append(ys.search_videos(query, 1))
            except Exception as error:  # pragma: no cover - reported by the assertion below
                failures.append(error)

        threads = [threading.Thread(target=search, args=(f"q{i}",)) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(failures, [])
        self.assertEqual(len(results), 6)
        self.assertEqual(len({id(loop) for loop in FakePyYt.loops}), 1)
        self.assertEqual(FakePyYt.sessions_created, 1)
        self.assertGreater(FakePyYt.max_active, 1)  # they really overlapped on the loop

    def test_an_error_in_one_query_does_not_break_the_worker(self):
        FakePyYt.error_for = {"bad"}
        with self.assertRaises(errors.ServiceError) as caught:
            ys.search_videos("bad", 1)
        self.assertIn("boom for bad", str(caught.exception))
        self.assertEqual(len(ys.search_videos("good", 1)), 1)
        self.assertTrue(self.worker.thread.is_alive())
        self.assertEqual(self.worker.loops_created, 1)
        self.assertEqual(FakePyYt.sessions_created, 1)

    def test_a_search_that_never_answers_times_out_as_a_service_error_and_the_worker_survives(self):
        FakePyYt.delay = 5
        with patch.object(ys, "SEARCH_TIMEOUT_SECONDS", -4.9):  # total wait: 0.1 s
            with self.assertRaises(errors.ServiceError):
                ys.search_videos("slow", 1)
        FakePyYt.delay = 0
        self.assertEqual(len(ys.search_videos("fast", 1)), 1)

    def test_shutdown_closes_the_session_on_the_loop_and_stops_the_thread(self):
        ys.search_videos("a", 1)
        thread, loop = self.worker.thread, self.worker.loop
        self.worker.shutdown()
        self.assertEqual(len(FakePyYt.close_calls), 1)
        self.assertIs(FakePyYt.close_calls[0], loop)  # closed on the loop that created it
        self.assertFalse(thread.is_alive())
        self.assertTrue(loop.is_closed())
        self.assertTrue(self.worker.closed)

    def test_shutdown_leaves_no_thread_behind(self):
        before = {t.ident for t in threading.enumerate()}
        for query in ("a", "b", "c"):
            ys.search_videos(query, 1)
        self.worker.shutdown()
        leftover = [t for t in threading.enumerate() if t.ident not in before and t.is_alive()]
        self.assertEqual(leftover, [])

    def test_shutdown_twice_and_without_any_search_is_harmless(self):
        self.worker.shutdown()
        self.worker.shutdown()
        self.assertEqual(FakePyYt.close_calls, [])

    def test_a_search_after_shutdown_is_a_clear_error(self):
        ys.search_videos("a", 1)
        self.worker.shutdown()
        with self.assertRaises(errors.ServiceError) as caught:
            ys.search_videos("b", 1)
        self.assertIn("shut down", str(caught.exception))

    def test_shutdown_while_a_search_is_running_does_not_hang(self):
        FakePyYt.delay = 5
        outcome = []
        thread = threading.Thread(target=lambda: outcome.append(self._search_outcome("slow")))
        thread.start()
        deadline = time.time() + 5
        while FakePyYt.active == 0 and time.time() < deadline:
            time.sleep(0.01)
        started = time.time()
        self.worker.shutdown()
        thread.join(5)
        self.assertLess(time.time() - started, 4)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcome, ["ServiceError"])

    def _search_outcome(self, query):
        try:
            ys.search_videos(query, 1)
            return "ok"
        except errors.ServiceError:
            return "ServiceError"

    def test_shutdown_from_the_loop_thread_itself_does_not_deadlock(self):
        ys.search_videos("a", 1)

        async def stop_from_inside():
            self.worker.shutdown()

        asyncio.run_coroutine_threadsafe(stop_from_inside(), self.worker.loop)
        deadline = time.time() + 5
        while self.worker.thread is not None and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.worker.closed)

    def test_the_timings_are_logged_in_one_line(self):
        with self.assertLogs("bot.services.youtube_search", level="INFO") as logs:
            ys.search_videos("a", 1)
        line = logs.output[0]
        for part in ("[SearchTiming]", "worker_start_ms=", "enqueue_ms=", "request_ms=", "parse_ms=", "total_ms="):
            self.assertIn(part, line)

    def test_a_second_search_does_not_pay_for_the_worker_start(self):
        with self.assertLogs("bot.services.youtube_search", level="INFO") as first:
            ys.search_videos("a", 1)
        with self.assertLogs("bot.services.youtube_search", level="INFO") as second:
            ys.search_videos("b", 1)
        self.assertNotIn("worker_start_ms=0.0 ", first.output[0])
        self.assertIn("worker_start_ms=0.0 ", second.output[0])

    def test_the_module_level_shutdown_closes_the_current_worker(self):
        ys.search_videos("a", 1)
        ys.shutdown()
        self.assertTrue(self.worker.closed)
        self.assertEqual(len(FakePyYt.close_calls), 1)

    def test_a_loop_running_in_the_calling_thread_is_not_a_problem(self):
        async def inside():
            return ys.search_videos("a", 1)

        self.assertEqual(len(asyncio.run(inside())), 1)
