"""Lets the user's Stop end any model request, wherever in the client code its answer is read."""
from __future__ import annotations

import contextlib
import socket
import weakref
from collections.abc import Iterator
from typing import Any

import httpx

from core.stop_signal import StopSignal, current_stop_signal

_CONNECTION = "openwand.connection"


def stop_hooks() -> dict[str, list]:
    """httpx event hooks that make one client's requests follow the current question's stop."""
    idle: weakref.WeakSet[Any] = weakref.WeakSet()  # the client's connections that no request uses now

    def follow_stop(request: httpx.Request) -> None:
        signal = current_stop_signal()
        signal.raise_if_stopped()
        connection = _Connection(signal, idle)
        request.extensions.update({_CONNECTION: connection, "trace": connection.trace})

    return {"request": [follow_stop], "response": [_follow_stop_while_reading]}


def _follow_stop_while_reading(response: httpx.Response) -> None:
    connection: _Connection = response.request.extensions[_CONNECTION]
    connection.opened(response.extensions.get("network_stream"))
    connection.signal.raise_if_stopped()
    response.stream = _StoppableStream(response.stream, connection)


class _Connection:
    """What one request runs on. The user's stop hangs it up.

    A model that is loading or thinking sends nothing, so whoever waits for its
    answer can't notice the stop on their own.
    """

    def __init__(self, signal: StopSignal, idle: weakref.WeakSet[Any]) -> None:
        self.signal = signal
        self._idle = idle
        self._network_stream: Any = None
        self._release = signal.on_stop(self._hang_up)

    def trace(self, step: str, info: dict[str, Any]) -> None:
        """httpcore reports its steps here, so a new connection is known before the model answers."""
        if step.endswith(("connect_tcp.complete", "start_tls.complete")):
            self.opened(info.get("return_value"))
        elif step.endswith(".failed"):
            # Hanging up makes the wait for the model fail. That is the stop, not a lost connection.
            self.signal.raise_if_stopped()

    def opened(self, network_stream: Any) -> None:
        self._network_stream = network_stream
        self._idle.discard(network_stream)
        if self.signal.stopped:
            self._hang_up()

    def done(self) -> None:
        """The answer was read. From here on the connection may serve another question."""
        self._release()
        if self._network_stream is not None:
            self._idle.add(self._network_stream)

    def _hang_up(self) -> None:
        # Which connection is used once more only shows when the model answers. Until then it is
        # among the idle ones, and the client opens a new one for any that it finds hung up.
        for stream in [self._network_stream] if self._network_stream is not None else list(self._idle):
            opened = stream.get_extra_info("socket")
            if isinstance(opened, socket.socket):
                with contextlib.suppress(OSError):
                    # The plain socket's shutdown: the TLS one also drops state the reader still uses.
                    socket.socket.shutdown(opened, socket.SHUT_RDWR)


class _StoppableStream(httpx.SyncByteStream):
    """A model's answer. Reading it raises ``StoppedByUser`` once the question is stopped."""

    def __init__(self, stream: httpx.SyncByteStream, connection: _Connection) -> None:
        self._stream = stream
        self._connection = connection

    def __iter__(self) -> Iterator[bytes]:
        signal = self._connection.signal
        try:
            for chunk in self._stream:
                signal.raise_if_stopped()
                yield chunk
        except Exception:
            # Hanging up makes the read fail. That is the stop, not a lost connection.
            signal.raise_if_stopped()
            raise
        signal.raise_if_stopped()

    def close(self) -> None:
        self._connection.done()
        self._stream.close()
