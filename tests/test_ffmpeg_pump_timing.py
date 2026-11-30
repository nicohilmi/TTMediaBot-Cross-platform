"""FFmpegPump schedule (no false late frames) and its diagnostic counters.

Everything runs on a fake monotonic clock: the pump's clock and its wait are replaced, so the
tests are exact and never sleep for the length of the audio they play.
"""
import queue
import threading
from unittest import TestCase

from bot.player import ffmpeg_engine as fe

FRAME = b"\x00" * fe.FRAME_BYTES
START = 1000.0
# Frames that are due the moment the timeline starts: the lead is SINK_LEAD_SECONDS of audio.
BURST = int(round(fe.SINK_LEAD_SECONDS / fe.FRAME_SECONDS)) + 1


class FakeClock:
    def __init__(self, now=START):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeBuffer:
    """Stands in for the decode queue. Items: a frame (bytes), ``("stall", seconds)`` (the
    decoder delivers nothing for that long: get() times out), a callable (run when reached) or
    ``None`` (end of stream)."""

    def __init__(self, clock, items):
        self.clock = clock
        self.items = list(items)

    def qsize(self):
        return sum(isinstance(item, bytes) for item in self.items)

    def get(self, timeout=None):
        while True:
            if not self.items:
                raise queue.Empty
            item = self.items[0]
            if callable(item):
                self.items.pop(0)
                item()
                continue
            if isinstance(item, tuple):
                _, remaining = item
                step = min(remaining, timeout or remaining)
                self.clock.advance(step)
                if remaining - step <= 1e-9:
                    self.items.pop(0)
                else:
                    self.items[0] = ("stall", remaining - step)
                raise queue.Empty
            self.items.pop(0)
            return item


class FakePause:
    """Replaces the engine's run event: waiting on it while paused lets ``pause_seconds`` pass."""

    def __init__(self, clock, pause_seconds):
        self.clock = clock
        self.pause_seconds = pause_seconds
        self.running = True

    def is_set(self):
        return self.running

    def set(self):
        self.running = True

    def clear(self):
        self.running = False

    def wait(self, timeout=None):
        if not self.running:
            self.clock.advance(self.pause_seconds)
            self.running = True
        return self.running


class FakeSink(fe.AudioSink):
    def __init__(self, clock):
        self.clock = clock
        self.times = []
        self.costs = {}  # write number -> seconds the sink blocks the caller
        self.ended = 0

    def write(self, pcm, sample_rate, channels):
        self.clock.advance(self.costs.get(len(self.times), 0.0))
        self.times.append(self.clock.now)
        return True

    def end(self):
        self.ended += 1


def run_pump(items, costs=None):
    """Play ``items`` through a real FFmpegEngine._pump on the fake clock."""
    clock = FakeClock()
    sink = FakeSink(clock)
    sink.costs = dict(costs or {})
    engine = fe.FFmpegEngine("ffmpeg", sink)
    engine._clock = clock
    engine._pump_wait = lambda session, delay: clock.advance(delay) or False
    session = fe._Session(1, 0.0, 1.0, 400)
    session.buffer = FakeBuffer(clock, items)
    engine._pump(session)
    return engine, session, sink, clock


class TimelineTests(TestCase):
    def test_the_first_frames_are_due_when_the_timeline_starts_not_before(self):
        timeline = fe._PumpTimeline()
        dues = []
        for _ in range(BURST + 4):
            dues.append(timeline.due(START) - START)
            timeline.advance()
        # the burst that builds the lead is due at once, never 120 ms in the past
        self.assertEqual(dues[:BURST], [0.0] * BURST)
        for earlier, later in zip(dues[BURST - 1:], dues[BURST:]):
            self.assertAlmostEqual(later - earlier, fe.FRAME_SECONDS)

    def test_the_lead_is_kept_not_cancelled(self):
        timeline = fe._PumpTimeline()
        timeline.due(START)
        for _ in range(100):
            timeline.advance()
        # frame 100 is presented 2.0 s in, so it is submitted SINK_LEAD_SECONDS earlier
        self.assertAlmostEqual(timeline.due(START) - START, 100 * fe.FRAME_SECONDS - fe.SINK_LEAD_SECONDS)

    def test_reset_starts_a_new_timeline_at_the_next_frame(self):
        timeline = fe._PumpTimeline()
        timeline.due(START)
        for _ in range(50):
            timeline.advance()
        timeline.reset()
        self.assertFalse(timeline.anchored)
        self.assertEqual(timeline.resets, 1)
        self.assertEqual(timeline.due(START + 30.0), START + 30.0)
        timeline.reset()
        timeline.reset()  # nothing to forget the second time
        self.assertEqual(timeline.resets, 2)

    def test_the_constants_are_unchanged(self):
        self.assertEqual(fe.SINK_LEAD_SECONDS, 0.12)
        self.assertEqual(fe.FRAME_SECONDS, 0.02)
        self.assertEqual(fe.LATE_FRAME_THRESHOLD_SECONDS, 0.06)


class PumpScheduleTests(TestCase):
    def test_a_plain_start_reports_no_late_frame_at_all(self):
        with self.assertNoLogs(level="WARNING"):
            engine, session, sink, clock = run_pump([FRAME] * 60 + [None])
        self.assertEqual(session.late_frames, 0)
        self.assertEqual(session.max_late, 0.0)
        self.assertEqual(session.sent_frames, 60)
        self.assertEqual(session.stats.resets, 0)

    def test_the_first_four_frames_do_not_trigger_the_120_ms_warning(self):
        # the old schedule called frames 1 to 4 late by 120, 100, 80 and 60 ms
        engine, session, sink, clock = run_pump([FRAME] * 12 + [None])
        self.assertEqual(session.late_frames, 0)
        self.assertEqual(session.max_late, 0.0)

    def test_frames_follow_the_20_ms_interval_after_the_burst(self):
        engine, session, sink, clock = run_pump([FRAME] * 80 + [None])
        offsets = [t - START for t in sink.times]
        self.assertEqual(offsets[:BURST], [0.0] * BURST)
        for earlier, later in zip(offsets[BURST - 1:], offsets[BURST:]):
            self.assertAlmostEqual(later - earlier, fe.FRAME_SECONDS, places=6)

    def test_a_blocking_sink_is_a_real_late_frame_and_is_counted(self):
        with self.assertLogs(level="WARNING") as logs:
            engine, session, sink, clock = run_pump([FRAME] * 60 + [None], costs={30: 0.2})
        self.assertGreaterEqual(session.late_frames, 1)
        # 0.2 s of blocking is 0.18 s behind the 20 ms frame that should have taken its place
        self.assertAlmostEqual(session.max_late, 0.2 - fe.FRAME_SECONDS, delta=0.005)
        self.assertEqual(session.underruns, 0)  # sink blocking is not an underrun
        self.assertEqual(session.stats.sink_slow_writes, 1)
        self.assertAlmostEqual(session.stats.write_max, 0.2, places=6)
        self.assertEqual(session.stats.resets, 0)  # below the reset threshold: no reset
        self.assertTrue(any("reaching the sink late" in line and "sink write max 200" in line for line in logs.output))

    def test_a_lateness_above_the_reset_threshold_resets_once_and_adds_no_false_late_frame(self):
        with self.assertLogs(level="WARNING"):
            engine, session, sink, clock = run_pump([FRAME] * 80 + [None], costs={30: 0.8})
        stats = session.stats
        self.assertEqual(stats.reset_reasons, {"lateness": 1})
        # exactly the frame that found the timeline lost: the new timeline adds none of its own
        self.assertEqual(session.late_frames, 1)
        self.assertAlmostEqual(session.max_late, 0.8 - fe.FRAME_SECONDS, delta=0.005)
        # after the reset the lead is rebuilt by a burst, then 20 ms apart again
        tail = [t for t in sink.times][32:]
        for earlier, later in zip(tail[BURST:], tail[BURST + 1:]):
            self.assertAlmostEqual(later - earlier, fe.FRAME_SECONDS, places=6)

    def test_pause_and_resume_do_not_create_late_frames(self):
        clock = FakeClock()
        sink = FakeSink(clock)
        engine = fe.FFmpegEngine("ffmpeg", sink)
        engine._clock = clock
        engine._pump_wait = lambda session, delay: clock.advance(delay) or False
        engine._run_event = FakePause(clock, pause_seconds=30.0)
        session = fe._Session(1, 0.0, 1.0, 400)
        session.buffer = FakeBuffer(
            clock, [FRAME] * 30 + [engine._run_event.clear] + [FRAME] * 30 + [None]
        )
        engine._pump(session)
        self.assertEqual(session.sent_frames, 60)
        self.assertEqual(session.late_frames, 0)
        self.assertEqual(session.stats.reset_reasons, {"pause": 1})
        self.assertGreaterEqual(sink.ended, 1)  # the sink was released while paused
        # the first frame after the pause is on a new timeline, not 30 s behind the old one
        self.assertAlmostEqual(sink.times[31] - sink.times[30], 30.0, delta=0.2)
        self.assertEqual(sink.times[31], sink.times[32])

    def test_an_underrun_is_counted_and_the_rebuilt_timeline_is_not_late(self):
        with self.assertLogs(level="WARNING") as logs:
            engine, session, sink, clock = run_pump(
                [FRAME] * 30 + [("stall", 0.3)] + [FRAME] * 40 + [None]
            )
        self.assertEqual(session.underruns, 1)
        self.assertAlmostEqual(session.underrun_seconds, 0.3, delta=0.15)
        self.assertEqual(session.late_frames, 0)
        self.assertEqual(session.stats.reset_reasons, {"empty buffer": 1})
        self.assertTrue(any("underrun #1" in line for line in logs.output))

    def test_a_stall_longer_than_the_release_time_closes_the_sink(self):
        with self.assertLogs(level="WARNING"):
            engine, session, sink, clock = run_pump(
                [FRAME] * 30 + [("stall", fe.UNDERRUN_RELEASE_SECONDS + 0.5)] + [FRAME] * 30 + [None]
            )
        self.assertGreaterEqual(sink.ended, 1)
        self.assertEqual(session.late_frames, 0)


class PumpStatsTests(TestCase):
    def test_underrun_timeline_lag_and_sink_blocking_are_kept_apart(self):
        # sink blocking only: visible in the sink counters although no frame is late enough to count
        with self.assertNoLogs(level="WARNING"):
            _, blocked, _, _ = run_pump([FRAME] * 60 + [None], costs={20: 0.05, 21: 0.05})
        self.assertEqual(blocked.underruns, 0)
        self.assertEqual(blocked.late_frames, 0)
        self.assertEqual(blocked.stats.sink_slow_writes, 2)
        # a decoder stall only: no slow sink write, and the sink is not what was late
        with self.assertLogs(level="WARNING"):
            _, starved, _, _ = run_pump([FRAME] * 30 + [("stall", 0.4)] + [FRAME] * 30 + [None])
        self.assertEqual(starved.underruns, 1)
        self.assertEqual(starved.stats.sink_slow_writes, 0)
        self.assertEqual(starved.late_frames, 0)

    def test_queue_depth_and_decoder_waits_are_recorded(self):
        _, session, _, _ = run_pump([FRAME] * 40 + [None])
        stats = session.stats
        self.assertEqual(stats.queue_high_water, 40)
        self.assertEqual(stats.queue_samples, 40)
        self.assertEqual(stats.frames, 40)
        self.assertEqual(stats.get_wait_max, 0.0)
        with self.assertLogs(level="WARNING"):
            _, starved, _, _ = run_pump([FRAME] * 20 + [("stall", 0.3)] + [FRAME] * 20 + [None])
        self.assertAlmostEqual(starved.stats.get_wait_max, 0.1, places=6)
        self.assertAlmostEqual(starved.stats.get_wait_total, 0.3, places=6)

    def test_write_durations_and_gaps_are_measured_with_the_fake_clock(self):
        stats = fe._PumpStats()
        stats.note_write(10.0, 10.001, 0.0005)
        stats.note_write(10.02, 10.021, 0.0005)
        stats.note_write(10.30, 10.35, 0.05)  # a 280 ms gap, then a slow write
        self.assertEqual(stats.writes, 3)
        self.assertAlmostEqual(stats.write_max, 0.05)
        self.assertAlmostEqual(stats.sink_call_max, 0.05)
        self.assertAlmostEqual(stats.gap_max, 0.279)
        self.assertEqual(stats.sink_slow_writes, 1)
        stats.break_gap()
        stats.note_write(60.0, 60.001)  # a pause is not counted as a gap
        self.assertAlmostEqual(stats.gap_max, 0.279)

    def test_describe_is_one_line_with_the_numbers(self):
        stats = fe._PumpStats()
        stats.note_get(0.004, 12)
        stats.note_write(1.0, 1.002, 0.001)
        stats.note_reset("pause")
        stats.note_reset("pause")
        stats.note_reset("underrun")
        text = stats.describe()
        self.assertNotIn("\n", text)
        for part in ("queue depth avg 12 / peak 12", "sink write max 2.0 ms", "3 timeline resets", "pause=2", "underrun=1"):
            self.assertIn(part, text)

    def test_the_summary_at_the_end_of_a_stalled_stream_carries_the_diagnostics(self):
        clock = FakeClock()
        sink = FakeSink(clock)
        engine = fe.FFmpegEngine("ffmpeg", sink)
        engine._clock = clock
        engine._pump_wait = lambda session, delay: clock.advance(delay) or False
        session = fe._Session(1, 0.0, 1.0, 400)
        session.buffer = FakeBuffer(clock, [FRAME] * 30 + [("stall", 0.3)] + [FRAME] * 30 + [None])
        engine._session = session
        with self.assertLogs(level="INFO") as logs:
            engine._pump(session)
        summary = [line for line in logs.output if "Stall summary" in line]
        self.assertEqual(len(summary), 1)
        self.assertIn("1 underruns", summary[0])
        self.assertIn("queue depth", summary[0])

    def test_nothing_is_logged_per_frame(self):
        with self.assertNoLogs(level="DEBUG"):
            run_pump([FRAME] * 100 + [None])
