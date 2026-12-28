"""A stand-in for the AI model behind the real Codex and Claude Code programs.

It speaks the streaming format each of them uses, so the programs run unchanged,
without an account and at no cost. A test says what the model does step by step,
in words that fit both programs. The step that comes next depends on how many of
the earlier ones the program has reported back, as it would with a real model.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass(frozen=True)
class Say:
    """The model writes, ``pause`` seconds between words."""

    text: str
    pause: float = 0.0


@dataclass(frozen=True)
class Run:
    """The model runs a command. ``outside`` is for one that the project's sandbox doesn't allow."""

    command: str
    outside: bool = False


@dataclass(frozen=True)
class Use:
    """The model uses one of the program's own tools."""

    tool: str
    given: dict[str, Any]


Step = Say | Run | Use


@dataclass
class Asked:
    """One request a program made to the model."""

    at: float
    said: str  # everything in the conversation, as the model gets it
    images: list[str]  # base64
    results: list[str]  # what the program reported back for the earlier steps
    answered: bool = False  # false for as long as the program hasn't taken the whole answer


@dataclass
class StandInModel:
    url: str
    steps: Sequence[Step] = ()
    asked: list[Asked] = field(default_factory=list)

    def wait_until_asked(self, times: int, seconds: float = 30.0) -> None:
        end = time.monotonic() + seconds
        while len(self.asked) < times:
            assert time.monotonic() < end, f"the model was asked {len(self.asked)} times, not {times}"
            time.sleep(0.01)


@contextmanager
def stand_in_model() -> Iterator[StandInModel]:
    model = StandInModel("")

    class Handler(_Handler):
        stand_in = model

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    model.url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield model
    finally:
        server.shutdown()
        server.server_close()


class _Handler(BaseHTTPRequestHandler):
    stand_in: StandInModel
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: object) -> None:
        pass

    def do_HEAD(self) -> None:
        self._json({})

    def do_GET(self) -> None:
        self._json({"object": "list", "data": [], "models": []})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        claude = "/messages" in self.path
        if "count_tokens" in self.path:
            self._json({"input_tokens": 100})
        elif claude or "/responses" in self.path:
            self._answer(body, claude)
        else:
            self._json({})

    def _json(self, value: dict[str, Any]) -> None:
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _answer(self, body: dict[str, Any], claude: bool) -> None:
        steps = self.stand_in.steps
        step: Step = Say("Done.")
        asked = _claude_asked(body) if claude else _codex_asked(body)
        if body.get("tools"):  # the programs also ask for titles and the like, without tools
            self.stand_in.asked.append(asked)
            if len(asked.results) < len(steps):
                step = steps[len(asked.results)]
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            for event in (_claude_answer if claude else _codex_answer)(step, _tool_names(body)):
                self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()
            asked.answered = True
        except OSError:
            pass  # the program hung up


def _tool_names(body: dict[str, Any]) -> set[str]:
    return {str(tool.get("name") or tool.get("type")) for tool in body.get("tools") or []}


def _words(step: Step) -> Iterator[str]:
    if isinstance(step, Say):
        for word in step.text.split():
            yield word + " "
            time.sleep(step.pause)


# --- Claude Code: https://platform.claude.com/docs/en/build-with-claude/streaming ---


def _claude_asked(body: dict[str, Any]) -> Asked:
    said, images, results = [], [], []
    for message in body.get("messages") or []:
        content = message.get("content")
        for block in [{"type": "text", "text": content}] if isinstance(content, str) else content or []:
            if block.get("type") == "text":
                said.append(block["text"])
            elif block.get("type") == "image":
                images.append(block["source"]["data"])
            elif block.get("type") == "tool_result":
                results.append(json.dumps(block.get("content"), ensure_ascii=False))
    return Asked(time.monotonic(), "\n".join(said), images, results)


def _claude_answer(step: Step, _tools: set[str]) -> Iterator[dict[str, Any]]:
    yield {"type": "message_start", "message": {
        "id": f"msg_{uuid.uuid4().hex}", "type": "message", "role": "assistant", "model": "stand-in", "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1},
    }}
    if isinstance(step, Say):
        yield {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}
        for word in _words(step):
            yield {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": word}}
    else:
        name, given = ("Bash", {"command": step.command}) if isinstance(step, Run) else (step.tool, step.given)
        yield {"type": "content_block_start", "index": 0, "content_block": {
            "type": "tool_use", "id": f"toolu_{uuid.uuid4().hex}", "name": name, "input": {},
        }}
        yield {"type": "content_block_delta", "index": 0, "delta": {
            "type": "input_json_delta", "partial_json": json.dumps(given),
        }}
    yield {"type": "content_block_stop", "index": 0}
    yield {"type": "message_delta", "usage": {"output_tokens": 10}, "delta": {
        "stop_reason": "end_turn" if isinstance(step, Say) else "tool_use", "stop_sequence": None,
    }}
    yield {"type": "message_stop"}


# --- Codex: https://platform.openai.com/docs/api-reference/responses-streaming ---


def _codex_asked(body: dict[str, Any]) -> Asked:
    said, images, results = [], [], []
    for item in body.get("input") or []:
        if "output" in item:
            results.append(json.dumps(item["output"], ensure_ascii=False))
        for block in item.get("content") or []:
            if block.get("type") in {"input_text", "output_text"}:
                said.append(block["text"])
            elif block.get("type") == "input_image":
                images.append(block["image_url"].partition(",")[2])
    return Asked(time.monotonic(), "\n".join(said), images, results)


def _codex_answer(step: Step, tools: set[str]) -> Iterator[dict[str, Any]]:
    response = {"id": f"resp_{uuid.uuid4().hex}", "object": "response", "status": "in_progress", "output": []}
    yield {"type": "response.created", "response": response}
    item_id = f"item_{uuid.uuid4().hex}"
    if isinstance(step, Say):
        message: dict[str, Any] = {"type": "message", "id": item_id, "role": "assistant", "content": []}
        yield {"type": "response.output_item.added", "output_index": 0, "item": message}
        text = ""
        for word in _words(step):
            text += word
            yield {
                "type": "response.output_text.delta", "item_id": item_id, "output_index": 0, "content_index": 0,
                "delta": word,
            }
        item = {**message, "content": [{"type": "output_text", "text": text, "annotations": []}]}
    else:
        if isinstance(step, Run):
            name = "exec_command" if "exec_command" in tools else "shell_command"
            given: dict[str, Any] = {"cmd" if name == "exec_command" else "command": step.command}
            if step.outside:
                given |= {"sandbox_permissions": "require_escalated", "justification": "It needs more access."}
        else:
            name, given = step.tool, step.given
        item = {
            "type": "function_call", "id": item_id, "call_id": f"call_{uuid.uuid4().hex}", "name": name,
            "arguments": json.dumps(given),
        }
    yield {"type": "response.output_item.done", "output_index": 0, "item": {**item, "status": "completed"}}
    yield {"type": "response.completed", "response": {**response, "status": "completed", "usage": {
        "input_tokens": 10, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 10,
        "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 20,
    }}}
