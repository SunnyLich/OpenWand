"""OpenWand reply-speed experiments. Writes results to .tmp/speed_bench_out.txt.

Run on Windows from the repo root: .venv\\Scripts\\python.exe scripts\\speed_bench.py [openwand] [claude]

Each variant asks one tiny question and records:
  start = time until the model session is ready (Claude: CLI init message)
  first = time until the first real answer text (not thinking, not status)
  total = time until the reply finished
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
OUT = ROOT / ".tmp" / "speed_bench_out.txt"
PROMPT = "Reply with exactly one word: hi"
ONLY = set(sys.argv[1:])


def log(line: str) -> None:
    print(line, flush=True)
    with OUT.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def fmt(value: float | None) -> str:
    return "  -  " if value is None else f"{value:5.2f}s"


def report(name: str, start: float | None, first: float | None, total: float | None, note: str = "") -> None:
    log(f"{name:<46} start {fmt(start)}  first {fmt(first)}  total {fmt(total)}  {note}")


# ---------------------------------------------------------------- Claude ----

def claude_options(**overrides):
    from claude_agent_sdk import ClaudeAgentOptions

    from core.harness_clients.claude import _claude_executable

    base = {
        "cwd": str(ROOT),
        "include_partial_messages": True,
        "permission_mode": "default",
        "allowed_tools": ["Read", "Glob", "Grep"],
    }
    cli = _claude_executable(required=False)
    if cli:
        base["cli_path"] = cli
    base.update(overrides)
    return ClaudeAgentOptions(**base)


async def _consume(messages, started: float) -> tuple[float | None, float | None, str]:
    start = first = None
    text = ""
    async for message in messages:
        name = type(message).__name__
        now = time.perf_counter() - started
        if name == "SystemMessage" and start is None:
            start = now
        elif name == "StreamEvent":
            event = getattr(message, "event", {}) or {}
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            if delta.get("type") == "text_delta" and delta.get("text") and first is None:
                first = now
        elif name == "AssistantMessage" and first is None:
            for block in getattr(message, "content", []) or []:
                if type(block).__name__ == "TextBlock" and getattr(block, "text", ""):
                    first = now
        elif name == "ResultMessage":
            text = str(getattr(message, "result", "") or "")
            if getattr(message, "is_error", False):
                raise RuntimeError(text or "Claude turn failed")
    return start, first, text


async def claude_one_shot(name: str, **overrides) -> None:
    from claude_agent_sdk import query

    async def prompt_stream():
        yield {"type": "user", "message": {"role": "user", "content": PROMPT}, "parent_tool_use_id": None}

    started = time.perf_counter()
    try:
        start, first, text = await _consume(query(prompt=prompt_stream(), options=claude_options(**overrides)), started)
        report(name, start, first, time.perf_counter() - started, repr(text[:20]))
    except Exception as exc:  # noqa: BLE001
        report(name, None, None, time.perf_counter() - started, f"ERROR {type(exc).__name__}: {str(exc)[:120]}")


async def claude_persistent(name: str, turns: int = 3, **overrides) -> None:
    from claude_agent_sdk import ClaudeSDKClient

    started = time.perf_counter()
    try:
        client = ClaudeSDKClient(options=claude_options(**overrides))
        await client.connect()
        report(f"{name} (connect)", time.perf_counter() - started, None, None)
        for turn in range(1, turns + 1):
            began = time.perf_counter()
            await client.query(PROMPT)
            _start, first, text = await _consume(client.receive_response(), began)
            report(f"{name} (turn {turn})", None, first, time.perf_counter() - began, repr(text[:20]))
        await client.disconnect()
    except Exception as exc:  # noqa: BLE001
        report(name, None, None, time.perf_counter() - started, f"ERROR {type(exc).__name__}: {str(exc)[:120]}")


async def claude_suite() -> None:
    import json

    log("--- Claude Agent (Claude Code via claude-agent-sdk) ---")
    current = {"effort": "high", "thinking": {"type": "adaptive", "display": "summarized"},
               "settings": json.dumps({"fastMode": False})}
    lean = {"setting_sources": [], "tools": [], "allowed_tools": [], "strict_mcp_config": True,
            "system_prompt": "You are OpenWand, a concise desktop assistant."}
    await claude_one_shot("C1 current settings (new process, high)", **current)
    await claude_one_shot("C2 no user/project settings", **{**current, "setting_sources": []})
    await claude_one_shot("C3 lean (no settings/tools/coding prompt)", **{**current, **lean})
    await claude_one_shot("C4 lean + effort low + no thinking",
                          **{**lean, "effort": "low", "thinking": {"type": "disabled"}})
    await claude_one_shot("C5 C4 + model haiku",
                          **{**lean, "effort": "low", "thinking": {"type": "disabled"}, "model": "haiku"})
    await claude_persistent("C6 persistent, lean low no-think",
                            **{**lean, "effort": "low", "thinking": {"type": "disabled"}})
    await claude_persistent("C7 persistent, lean low no-think haiku",
                            **{**lean, "effort": "low", "thinking": {"type": "disabled"}, "model": "haiku"})


# ---------------------------------------------------------- OpenWand LLM ----

def openwand_stream(name: str, **kwargs) -> None:
    from core.llm_clients.client import stream_response

    started = time.perf_counter()
    first = None
    parts: list[str] = []
    try:
        for chunk in stream_response(PROMPT, max_tokens=64, use_tools=False, **kwargs):
            if str(getattr(chunk, "kind", "answer") or "answer") != "answer":
                continue
            if str(chunk) and first is None:
                first = time.perf_counter() - started
            parts.append(str(chunk))
        report(name, None, first, time.perf_counter() - started, repr("".join(parts)[:20]))
    except Exception as exc:  # noqa: BLE001
        report(name, None, None, time.perf_counter() - started, f"ERROR {type(exc).__name__}: {str(exc)[:120]}")


def openwand_suite() -> None:
    import config

    log(f"--- OpenWand mode ({config.LLM_PROVIDER} / {config.LLM_MODEL}) ---")
    for effort in ("high", "low", "none"):
        openwand_stream(f"G reasoning {effort} (1st)", reasoning_effort=effort)
        openwand_stream(f"G reasoning {effort} (2nd)", reasoning_effort=effort)


def main() -> None:
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(f"speed bench {time.strftime('%Y-%m-%d %H:%M:%S')}  prompt={PROMPT!r}\n", encoding="utf-8")
    try:
        import config  # noqa: F401  (loads .env and secrets)
    except Exception:
        log("config import failed:\n" + traceback.format_exc())
    if not ONLY or "openwand" in ONLY:
        openwand_suite()
    if not ONLY or "claude" in ONLY:
        asyncio.run(claude_suite())
    log("done")


if __name__ == "__main__":
    main()
