from __future__ import annotations
import itertools
import logging
import threading
import time
from threading import Thread
from queue import Queue
from typing import TYPE_CHECKING, Any, Callable, Optional

if TYPE_CHECKING:
    from bot.commands import CommandProcessor


class Task:
    """One piece of background work (a download, an upload ...) queued by a command.

    A task runs to the end once it has been accepted. The only ways it does not run are explicit
    and logged: somebody called ``cancel()`` on it before it started, or the processor was shut
    down. A later command (``v 50``, ``s``, ``c`` ...) never cancels it.
    """

    _ids = itertools.count(1)

    def __init__(
        self,
        function: Callable[..., None],
        args: Any,
        kwargs: Any,
        name: str = "",
    ) -> None:
        self.id = next(Task._ids)
        self.function = function
        self.args = args
        self.kwargs = kwargs
        self.name = name or getattr(function, "__qualname__", repr(function))
        self.queued_at = time.perf_counter()
        self._cancelled = threading.Event()
        self.cancel_reason = ""
        self.started = False

    def cancel(self, reason: str = "cancelled") -> bool:
        """Cancel the task if it has not started yet. Returns True when that worked.

        A task that is already running cannot be interrupted safely and goes on to its end.
        """
        if self.started:
            return False
        self.cancel_reason = reason
        self._cancelled.set()
        return True

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()


class TaskProcessor(Thread):
    def __init__(self, command_processor: Optional[CommandProcessor] = None) -> None:
        super().__init__(daemon=True, name="TaskProcessor")
        self.command_processor = command_processor
        self.task_queue: Queue[Optional[Task]] = Queue()
        self._closed = False

    def submit(self, task: Task) -> Task:
        """Queue ``task``. After close() nothing is accepted, and that is logged, not silent."""
        if self._closed:
            task.cancel("the task processor is shut down")
            logging.warning(
                f"[PlaybackTiming] task_cancelled id={task.id} function={task.name!r} "
                f"reason={task.cancel_reason!r}"
            )
            return task
        self.task_queue.put(task)
        logging.info(
            "[PlaybackTiming] task_queued "
            f"id={task.id} function={task.name!r} pending_tasks={self.task_queue.qsize()}"
        )
        return task

    def close(self) -> None:
        """Stop the worker. Tasks still waiting are cancelled (and logged); a running one finishes."""
        self._closed = True
        self.task_queue.put(None)

    def run(self) -> None:
        while True:
            task = self.task_queue.get()
            if task is None:
                self._cancel_remaining()
                return
            self._execute(task)

    def _cancel_remaining(self) -> None:
        while True:
            try:
                task = self.task_queue.get_nowait()
            except Exception:
                return
            if task is None:
                continue
            task.cancel("the task processor was shut down")
            self._log_cancelled(task)

    @staticmethod
    def _log_cancelled(task: Task) -> None:
        logging.info(
            f"[PlaybackTiming] task_cancelled id={task.id} function={task.name!r} "
            f"reason={task.cancel_reason!r}"
        )

    def _execute(self, task: Task) -> None:
        queue_wait_ms = (time.perf_counter() - task.queued_at) * 1000
        if self._closed and not task.cancelled:
            task.cancel("the task processor was shut down")
        if task.cancelled:
            self._log_cancelled(task)
            return
        task.started = True
        logging.info(
            "[PlaybackTiming] task_started "
            f"id={task.id} function={task.name!r} queue_wait_ms={queue_wait_ms:.2f} "
            f"pending_tasks={self.task_queue.qsize()}"
        )
        started_at = time.perf_counter()
        try:
            task.function(*task.args, **task.kwargs)
        except Exception as e:
            logging.error(
                f"[PlaybackTiming] task_failed id={task.id} function={task.name!r} error={e!r}",
                exc_info=True,
            )
            return
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        logging.info(
            f"[PlaybackTiming] task_completed id={task.id} function={task.name!r} elapsed_ms={elapsed_ms:.2f}"
        )
