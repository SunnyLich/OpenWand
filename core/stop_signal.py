"""The user's Stop for one question, shared by everything that works on it.

Hiding an answer is not stopping it: the model keeps writing, and tools keep
changing files. Whoever does work for a question registers here how that work is
cut short, and checks here before starting more of it.
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import threading
from collections.abc import Callable, Iterator

log = logging.getLogger("openwand.stop")


class StoppedByUser(BaseException):
    """The user stopped this question.

    Not an ``Exception``, for the reason asyncio.CancelledError isn't one: code that
    retries or tries another model after an error must not carry on after a stop.
    """

    # The brain host passes this on, so the app doesn't report a stop as a failure.
    user_cancelled = True

    def __init__(self) -> None:
        super().__init__("Stopped by the user")


class StopSignal:
    """Says whether one question was stopped, and tells the ones working on it."""

    def __init__(self) -> None:
        self._stopped = threading.Event()
        self._lock = threading.Lock()
        self._listeners: list[Callable[[], None]] = []

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    def raise_if_stopped(self) -> None:
        if self.stopped:
            raise StoppedByUser

    def stop(self) -> None:
        """Stop the question. Later calls do nothing."""
        with self._lock:
            if self.stopped:
                return
            self._stopped.set()
            listeners, self._listeners = self._listeners, []
        for listener in listeners:
            self._tell(listener)

    def on_stop(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` when the question is stopped, or now if it already is.

        It runs on the thread that stops the question, so it must not wait for
        anything. Returns a function that takes the listener back.
        """
        with self._lock:
            if not self.stopped:
                self._listeners.append(listener)
                return lambda: self._forget(listener)
        self._tell(listener)
        return lambda: None

    def _forget(self, listener: Callable[[], None]) -> None:
        with self._lock, contextlib.suppress(ValueError):
            self._listeners.remove(listener)

    @staticmethod
    def _tell(listener: Callable[[], None]) -> None:
        try:
            listener()
        except Exception:  # one that fails must not keep the others running
            log.exception("could not pass on the user's stop")

    @contextlib.contextmanager
    def governs_this_thread(self) -> Iterator[None]:
        """Make this the signal that ``current_stop_signal`` finds inside the block."""
        token = _CURRENT.set(self)
        try:
            yield
        finally:
            _CURRENT.reset(token)


_CURRENT: contextvars.ContextVar[StopSignal | None] = contextvars.ContextVar("openwand_stop_signal", default=None)


def current_stop_signal() -> StopSignal:
    """The signal of the question this thread works on; one that never fires if there is none."""
    return _CURRENT.get() or StopSignal()
