"""The user's Stop: who hears it, and that it ends a model request that is waiting or being read."""
from __future__ import annotations

import asyncio
import http.server
import threading
import time
from collections.abc import Iterator

import httpx
import pytest

from core.auth import copilot_client
from core.stop_signal import StoppedByUser, StopSignal, current_stop_signal
from core.system.sdk_clients import httpx_client


def test_everyone_who_listens_hears_the_stop_once() -> None:
    signal, heard = StopSignal(), []
    signal.on_stop(lambda: heard.append("first"))
    signal.on_stop(lambda: 1 / 0)  # one that fails doesn't keep the others from hearing it
    signal.on_stop(lambda: heard.append("last"))
    take_back = signal.on_stop(lambda: heard.append("gone"))
    take_back()

    signal.stop()
    signal.stop()

    assert heard == ["first", "last"]


def test_whoever_comes_after_the_stop_hears_it_at_once() -> None:
    signal, heard = StopSignal(), []
    signal.stop()
    signal.on_stop(lambda: heard.append("late"))
    assert heard == ["late"]
    with pytest.raises(StoppedByUser):
        signal.raise_if_stopped()


def test_a_question_only_follows_its_own_stop() -> None:
    signal = StopSignal()
    with signal.governs_this_thread():
        assert current_stop_signal() is signal
    signal.stop()
    assert not current_stop_signal().stopped


def test_code_that_retries_after_an_error_does_not_carry_on_after_a_stop() -> None:
    signal, tries = StopSignal(), []
    signal.stop()

    def ask_with_retries() -> None:
        for _ in range(3):
            try:
                tries.append("model")
                signal.raise_if_stopped()
            except Exception:
                continue

    with pytest.raises(StoppedByUser):
        ask_with_retries()
    assert tries == ["model"]


@pytest.fixture
def slow_model() -> Iterator[str]:
    """A model server that answers ``/short`` at once and keeps the connection.

    ``/thinking`` says nothing at all, and ``/writing`` never gets to the end of its answer.
    """
    done = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            if self.path == "/thinking":
                done.wait(20)
                return
            if self.path == "/short":
                caller = str(self.client_address[1]).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(caller)))
                self.end_headers()
                self.wfile.write(caller)
                return
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                while not done.wait(0.05):
                    self.wfile.write(b"5\r\nword \r\n")
                    self.wfile.flush()
            except OSError:
                pass

        def log_message(self, *_args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    done.set()
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("path", ["thinking", "writing"])
def test_a_stop_ends_a_model_request(slow_model: str, path: str) -> None:
    signal = StopSignal()
    with signal.governs_this_thread(), httpx_client(timeout=20, trust_env=False) as client:
        threading.Timer(0.3, signal.stop).start()
        started = time.monotonic()
        with pytest.raises(StoppedByUser):
            client.get(f"{slow_model}/{path}")
        assert time.monotonic() - started < 3


def test_a_stop_ends_a_request_that_waits_on_a_connection_used_before(slow_model: str) -> None:
    """An agent's second step reuses the connection of the first."""
    signal = StopSignal()
    with httpx_client(timeout=20, trust_env=False) as client:
        with signal.governs_this_thread():
            first, second = client.get(f"{slow_model}/short").text, client.get(f"{slow_model}/short").text
            assert first == second  # the same connection
            threading.Timer(0.3, signal.stop).start()
            started = time.monotonic()
            with pytest.raises(StoppedByUser):
                client.get(f"{slow_model}/thinking")
            assert time.monotonic() - started < 3
        assert client.get(f"{slow_model}/short").text != first  # the next question gets a new one


def test_a_model_that_says_nothing_still_runs_into_the_time_limit(slow_model: str) -> None:
    with StopSignal().governs_this_thread(), httpx_client(timeout=0.5, trust_env=False) as client:
        started = time.monotonic()
        with pytest.raises(httpx.ReadTimeout):
            client.get(f"{slow_model}/thinking")
        assert 0.4 < time.monotonic() - started < 3


def test_nothing_is_sent_after_a_stop(slow_model: str) -> None:
    signal = StopSignal()
    signal.stop()
    with signal.governs_this_thread(), httpx_client(timeout=20, trust_env=False) as client:
        with pytest.raises(StoppedByUser):
            client.get(f"{slow_model}/writing")


def test_a_stop_ends_the_wait_for_copilot() -> None:
    """Copilot's SDK has a connection of its own, so there it is the wait that ends."""
    signal, closed = StopSignal(), []

    async def answer_that_never_comes() -> None:
        try:
            await asyncio.sleep(20)
        finally:
            closed.append(True)

    with signal.governs_this_thread():
        threading.Timer(0.2, signal.stop).start()
        started = time.monotonic()
        with pytest.raises(StoppedByUser):
            asyncio.run(copilot_client._until_stopped(answer_that_never_comes()))
    assert closed == [True] and time.monotonic() - started < 3


def test_an_answer_that_was_not_stopped_arrives_whole_even_if_another_question_is(slow_model: str) -> None:
    """The next question may get the same connection; an earlier question's stop must not cut it."""
    earlier = StopSignal()
    with httpx_client(timeout=20, trust_env=False) as client:
        with earlier.governs_this_thread(), client.stream("GET", f"{slow_model}/writing") as response:
            assert next(response.iter_bytes()).startswith(b"word")
        with client.stream("GET", f"{slow_model}/writing") as response:
            words = response.iter_bytes()
            next(words)
            earlier.stop()
            assert next(words).startswith(b"word")
