"""Which ffmpeg network notices are a WARNING: only what is final, not every retry."""
import io
import logging
import threading
from types import SimpleNamespace
from unittest import TestCase

from bot.player import ffmpeg_engine as fe

RECONNECT = "[https @ 0x55d] Will reconnect at 1048576 in 0 second(s), error=Connection reset by peer."
WSAECONNRESET = "[https @ 0x55d] Will reconnect at 2097152 in 1 second(s), error=Error number -10054 occurred."
PULL = "[tls @ 0x55d] Error in the pull function."
SERVER_503_RETRY = "[https @ 0x55d] Will reconnect at 4096 in 2 second(s), error=Server returned 503 Service Unavailable."


def read_stderr(lines, session=None):
    """Feed ``lines`` through the engine's stderr reader; returns (engine, session)."""
    engine = fe.FFmpegEngine("ffmpeg", fe.AudioSink())
    session = session or fe._Session(1, 0.0, 1.0, 400)
    data = "".join(line + "\n" for line in lines).encode("utf-8")
    session.proc = SimpleNamespace(stderr=io.BytesIO(data))
    engine._read_stderr(session)
    return engine, session


class ClassificationTests(TestCase):
    def level(self, line):
        result = fe.classify_network_notice(line)
        return None if result is None else result[0]

    def test_a_retry_that_ffmpeg_announces_is_not_a_warning(self):
        for line in (RECONNECT, WSAECONNRESET, PULL, SERVER_503_RETRY):
            with self.subTest(line=line):
                self.assertEqual(self.level(line), logging.DEBUG)

    def test_a_refusal_the_server_will_repeat_is_a_warning(self):
        for status in ("401 Unauthorized", "403 Forbidden", "404 Not Found"):
            with self.subTest(status=status):
                self.assertEqual(self.level(f"[https @ 0x1] HTTP error {status}"), logging.WARNING)
        self.assertEqual(self.level("[http @ 0x1] Server returned 403 Forbidden (access denied)"), logging.WARNING)

    def test_a_failed_reconnect_is_a_warning(self):
        for line in (
            "[https @ 0x1] Failed to reconnect at 4096",
            "[https @ 0x1] Reconnect failed: Connection timed out",
        ):
            with self.subTest(line=line):
                self.assertEqual(self.level(line), logging.WARNING)

    def test_other_http_errors_are_judged_by_status_and_retry_not_by_the_words(self):
        # a 5xx / 429 that nobody retries
        self.assertEqual(self.level("[http @ 0x1] Server returned 5XX Server Error reply"), logging.WARNING)
        self.assertEqual(self.level("[https @ 0x1] HTTP error 429 Too Many Requests"), logging.WARNING)
        # "HTTP error" with no status proves nothing
        self.assertEqual(self.level("[https @ 0x1] HTTP error"), logging.INFO)

    def test_lines_about_something_else_are_not_notices(self):
        for line in ("Stream #0:0: Audio: opus, 48000 Hz", "  Duration: 00:03:14.30", "size=N/A time=00:00:01"):
            self.assertIsNone(fe.classify_network_notice(line))


class StderrLoggingTests(TestCase):
    def test_a_normal_reconnect_is_not_logged_as_a_warning(self):
        with self.assertNoLogs(level="INFO"):
            _, session = read_stderr([RECONNECT])
        self.assertEqual(session.network_notices, 0)
        self.assertEqual(session.transient_notices, 1)
        self.assertEqual(session.reconnects, 1)

    def test_a_connection_reset_that_recovers_stays_quiet(self):
        with self.assertNoLogs(level="INFO"):
            _, session = read_stderr(
                ["Input #0, matroska,webm, from 'x':", PULL, WSAECONNRESET, "  Stream #0:0: Audio: opus, 48000 Hz"]
            )
        self.assertEqual(session.network_notices, 0)
        self.assertEqual(session.transient_notices, 2)
        self.assertEqual(session.reconnects, 1)
        self.assertTrue(session.stream_ready)  # the stream went on

    def test_the_reconnect_is_still_visible_at_debug_level(self):
        with self.assertLogs(level="DEBUG") as logs:
            read_stderr([WSAECONNRESET])
        self.assertTrue(any("10054" in line and line.startswith("DEBUG") for line in logs.output))

    def test_http_403_is_a_warning(self):
        with self.assertLogs(level="WARNING") as logs:
            _, session = read_stderr(["[https @ 0x1] HTTP error 403 Forbidden"])
        self.assertEqual(len(logs.output), 1)
        self.assertTrue(logs.output[0].startswith("WARNING"))
        self.assertIn("403", logs.output[0])
        self.assertEqual(session.network_notices, 1)

    def test_http_404_is_a_warning(self):
        with self.assertLogs(level="WARNING") as logs:
            read_stderr(["[https @ 0x1] HTTP error 404 Not Found"])
        self.assertIn("404", logs.output[0])

    def test_a_failed_reconnect_is_a_warning(self):
        with self.assertLogs(level="WARNING") as logs:
            read_stderr([RECONNECT, "[https @ 0x1] Failed to reconnect at 1048576"])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("Failed to reconnect", logs.output[0])

    def test_a_503_that_is_being_retried_is_quiet_but_a_final_one_is_not(self):
        with self.assertNoLogs(level="INFO"):
            read_stderr([SERVER_503_RETRY])
        with self.assertLogs(level="WARNING"):
            read_stderr(["[http @ 0x1] Server returned 5XX Server Error reply"])

    def test_a_flood_is_capped_per_stream_and_fatal_notices_are_not_drowned(self):
        with self.assertLogs(level="DEBUG") as logs:
            _, session = read_stderr(
                [RECONNECT] * 100 + ["[https @ 0x1] HTTP error 403 Forbidden"] * 40
            )
        self.assertEqual(session.transient_notices, 100)
        self.assertEqual(session.network_notices, fe.MAX_NETWORK_NOTICES_PER_STREAM)
        debug = [line for line in logs.output if line.startswith("DEBUG")]
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertEqual(len(debug), fe.MAX_NETWORK_NOTICES_PER_STREAM)
        self.assertEqual(len(warnings), fe.MAX_NETWORK_NOTICES_PER_STREAM)

    def test_links_cookies_and_tokens_never_reach_the_log_or_the_error_text(self):
        secret_url = (
            "https://rr1---sn-2uuxa3vh.googlevideo.com/videoplayback?sig=SECRETSIG&key=SECRETKEY"
            "&expire=1&ip=203.0.113.9"
        )
        with self.assertLogs(level="DEBUG") as logs:
            _, session = read_stderr(
                [
                    f"[https @ 0x1] HTTP error 403 Forbidden while opening '{secret_url}'",
                    "[https @ 0x1] Will reconnect, Cookie: SID=SECRETSID; HSID=SECRETHSID",
                    "[https @ 0x1] Will reconnect, Authorization: Bearer SECRETBEARER",
                ]
            )
        everything = "\n".join(logs.output) + "\n".join(session.stderr_tail)
        for secret in ("SECRETSIG", "SECRETKEY", "SECRETSID", "SECRETHSID", "SECRETBEARER", "203.0.113.9"):
            self.assertNotIn(secret, everything)
        self.assertIn("rr1---sn-2uuxa3vh.googlevideo.com", everything)  # the host stays: it helps

    def test_redaction_keeps_ordinary_lines_unchanged(self):
        line = "[https @ 0x1] HTTP error 403 Forbidden"
        self.assertEqual(fe.redact_notice(line), line)
        self.assertEqual(
            fe.redact_notice("Opening 'https://u:pw@host.test/a/b?x=1' for reading"),
            "Opening 'https://host.test/...' for reading",
        )


class EndOfStreamTests(TestCase):
    def test_recovered_notices_are_summed_up_at_info_level_when_the_stream_ends_well(self):
        engine = fe.FFmpegEngine("ffmpeg", fe.AudioSink())
        session = fe._Session(1, 0.0, 1.0, 400)
        engine._session = session
        session.returncode = 0
        session.transient_notices, session.reconnects = 5, 3
        with self.assertLogs(level="INFO") as logs:
            engine._finish(session)
        self.assertFalse([line for line in logs.output if line.startswith("WARNING")])
        self.assertTrue(any("5" in line and "3 reconnects" in line for line in logs.output))

    def test_an_ffmpeg_exit_with_an_error_is_a_warning(self):
        ended = threading.Event()
        seen = []
        engine = fe.FFmpegEngine("ffmpeg", fe.AudioSink(), on_end=lambda reason, error: (seen.append((reason, error)), ended.set()))
        session = fe._Session(1, 0.0, 1.0, 400)
        engine._session = session
        session.returncode = 1
        session.stderr_tail.extend(["[https @ 0x1] HTTP error 403 Forbidden"])
        with self.assertLogs(level="WARNING") as logs:
            engine._finish(session)
        self.assertTrue(ended.wait(1) or seen)
        self.assertEqual(seen[0][0], fe.END_ERROR)
        self.assertTrue(any("Playback ended with an error" in line and "403" in line for line in logs.output))

    def test_the_start_watchdog_giving_a_stream_up_is_a_warning(self):
        ended = threading.Event()
        seen = []
        engine = fe.FFmpegEngine("ffmpeg", fe.AudioSink(), on_end=lambda reason, error: (seen.append((reason, error)), ended.set()))
        session = fe._Session(1, 0.0, 1.0, 400, playlist=True)
        engine._session = session
        with self.assertLogs(level="WARNING") as logs:
            engine._abort_stalled(session, "no audio arrived 25 s after the start")
        self.assertTrue(ended.wait(2))
        self.assertEqual(seen[0][0], fe.END_ERROR)
        self.assertIn("no audio arrived", seen[0][1])
        self.assertTrue(any("Giving up on a stream" in line for line in logs.output))
