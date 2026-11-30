"""TaskProcessor: a queued task is never dropped because another command came in."""
import threading
from types import SimpleNamespace
from unittest import TestCase

from bot.commands.command import Command
from bot.commands.task_processor import Task, TaskProcessor


def start():
    processor = TaskProcessor(SimpleNamespace(current_command_id=1))
    processor.start()
    return processor


def wait_idle(processor):
    done = threading.Event()
    processor.submit(Task(done.set, (), {}))
    assert done.wait(5), "the worker did not get to the marker task"


class TaskProcessorTests(TestCase):
    def setUp(self):
        self.processor = start()
        self.addCleanup(self.processor.close)

    def test_a_task_runs_whatever_the_current_command_is(self):
        ran = []
        # A is queued while command 1 is current; the command processor moves on to "B" meanwhile.
        self.processor.command_processor.current_command_id = 2
        self.processor.submit(Task(ran.append, ("A",), {}))
        wait_idle(self.processor)
        self.assertEqual(ran, ["A"])

    def test_a_slow_first_task_and_a_new_command_do_not_lose_the_queued_one(self):
        gate, ran = threading.Event(), []
        self.processor.submit(Task(lambda: (gate.wait(5), ran.append("first")), (), {}))
        self.processor.submit(Task(ran.append, ("second",), {}))
        self.processor.command_processor.current_command_id = 99  # "v 50" arrives
        gate.set()
        wait_idle(self.processor)
        self.assertEqual(ran, ["first", "second"])

    def test_two_tasks_run_in_order(self):
        ran = []
        for name in ("a", "b"):
            self.processor.submit(Task(ran.append, (name,), {}))
        wait_idle(self.processor)
        self.assertEqual(ran, ["a", "b"])

    def test_one_task_can_be_cancelled_and_the_other_still_runs(self):
        gate, ran = threading.Event(), []
        self.processor.submit(Task(gate.wait, (5,), {}))  # keeps the worker busy
        first = self.processor.submit(Task(ran.append, ("cancelled",), {}))
        self.processor.submit(Task(ran.append, ("kept",), {}))
        with self.assertLogs(level="INFO") as logs:
            self.assertTrue(first.cancel("not wanted any more"))
            gate.set()
            wait_idle(self.processor)
        self.assertEqual(ran, ["kept"])
        self.assertTrue(any("task_cancelled" in line and "not wanted any more" in line for line in logs.output))

    def test_a_task_that_already_started_cannot_be_cancelled(self):
        started, release, ran = threading.Event(), threading.Event(), []

        def work():
            started.set()
            release.wait(5)
            ran.append("done")

        task = self.processor.submit(Task(work, (), {}))
        self.assertTrue(started.wait(5))
        self.assertFalse(task.cancel())
        release.set()
        wait_idle(self.processor)
        self.assertEqual(ran, ["done"])

    def test_an_exception_does_not_kill_the_worker_and_is_logged(self):
        ran = []

        def boom():
            raise RuntimeError("download failed")

        with self.assertLogs(level="ERROR") as logs:
            self.processor.submit(Task(boom, (), {}))
            self.processor.submit(Task(ran.append, ("after",), {}))
            wait_idle(self.processor)
        self.assertEqual(ran, ["after"])
        self.assertTrue(self.processor.is_alive())
        self.assertTrue(any("task_failed" in line and "download failed" in line for line in logs.output))

    def test_every_stage_is_logged(self):
        with self.assertLogs(level="INFO") as logs:
            self.processor.submit(Task(lambda: None, (), {}, name="my_task"))
            wait_idle(self.processor)
        text = "\n".join(logs.output)
        for stage in ("task_queued", "task_started", "task_completed"):
            self.assertIn(stage, text)

    def test_close_cancels_what_is_waiting_and_says_so(self):
        gate, ran = threading.Event(), []
        processor = start()
        processor.submit(Task(gate.wait, (5,), {}))
        waiting = processor.submit(Task(ran.append, ("never",), {}))
        with self.assertLogs(level="INFO") as logs:
            processor.close()
            gate.set()
            processor.join(5)
        self.assertEqual(ran, [])
        self.assertTrue(waiting.cancelled)
        self.assertTrue(any("task_cancelled" in line for line in logs.output))

    def test_nothing_is_accepted_after_close_and_it_is_logged(self):
        processor = start()
        processor.close()
        processor.join(5)
        with self.assertLogs(level="WARNING") as logs:
            task = processor.submit(Task(lambda: None, (), {}))
        self.assertTrue(task.cancelled)
        self.assertTrue(any("task_cancelled" in line for line in logs.output))


class RunAsyncTests(TestCase):
    def test_run_async_queues_a_task_and_returns_it(self):
        processor = start()
        self.addCleanup(processor.close)
        command = object.__new__(Command)
        command._task_processor = processor
        ran = threading.Event()
        task = command.run_async(ran.set)
        self.assertIsInstance(task, Task)
        self.assertTrue(ran.wait(5))
