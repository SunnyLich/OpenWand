"""Lets the user's Stop end any model request, wherever in the client code its answer is read."""
from __future__ import annotations

import math
import time
from collections.abc import Callable
from functools import partial
from typing import Any

import httpcore
import httpx

from core.stop_signal import current_stop_signal

_LOOKS_FOR_A_STOP_EVERY = 0.1  # seconds


def follow_stop(request: httpx.Request) -> None:
    """httpx request hook: the request ends once the question that this thread works on is stopped."""
    current_stop_signal().raise_if_stopped()
    request.extensions["trace"] = _on_step


def _on_step(step: str, info: dict[str, Any]) -> None:
    """httpcore reports its steps for a request here. A connection serves later requests too."""
    if step.endswith(("connect_tcp.complete", "start_tls.complete")):
        connection = info["return_value"]
        connection.read = partial(_read_unless_stopped, connection.read)
    elif step.endswith("send_request_headers.started"):
        current_stop_signal().raise_if_stopped()  # it may have come while connecting


def _read_unless_stopped(read: Callable[..., bytes], max_bytes: int, timeout: float | None = None) -> bytes:
    """Read from the model in short waits, with a look for the user's stop before each.

    A model that is loading or thinking sends nothing, and on Windows a wait goes on even
    after another thread has closed the connection.
    """
    signal = current_stop_signal()
    gives_up = math.inf if timeout is None else time.monotonic() + timeout
    while True:
        signal.raise_if_stopped()
        left = gives_up - time.monotonic()
        try:
            return read(max_bytes, timeout=min(_LOOKS_FOR_A_STOP_EVERY, max(left, 0.001)))
        except httpcore.ReadTimeout:
            if left <= _LOOKS_FOR_A_STOP_EVERY:
                raise
