# Handoff: Screen Guide in every mode, and reply speed

Written 2026-12-13 for the next Claude session on another computer. The user (SunnyLich) wants replies in
**Traditional Chinese, in point form, not paragraphs**.

## User preferences learned in this session

- Reply in Traditional Chinese; short, point form.
- Ask before taking over the screen; the user prefers background/automatic work. (An earlier "don't touch
  Discord" request was only for a call that has since ended.)
- Screen Guide focus behaviour must not be more aggressive than Claude/Codex computer use. `AttachThreadInput`
  is accepted (the user is idle while waiting for a guide). No synthetic key presses.
- No requirement on the user besides the app being open: no clicking the app first, no app "behind OpenWand".
- Privacy: only program names (not window titles) may go to the model.
- 2 GB local models are too big to keep resident.

## What changed (commit "Screen Guide: any app, every mode, plan shown")

- **Claude Agent mode**: `core/harness_clients/claude.py` offers `show_screen_guide` as an in-process SDK MCP tool
  (`mcp__openwand__show_screen_guide`, auto-allowed because OpenWand shows its own warning).
- **ChatGPT/Codex mode**: `core/harness_clients/codex.py` registers the guide as a Codex *dynamic tool*
  (`dynamicTools` on `thread/start`, also sent on `thread/resume` with a fallback) and answers the server request
  `item/tool/call`. **Unverified on a real Codex**: the reply shape is
  `{"contentItems": [{"type": "inputText", "text": ...}], "success": bool}` from the docs; if Codex rejects it,
  check the app-server schema (`codex app-server generate-json-schema`) and fix `_answer_dynamic_tool`.
- **Any open app**: the model gets the open *program names* each turn as the `app` enum
  (`screen_guide.with_open_apps`, `native.screen_guide.find_app`). Same program, several windows: visible beats
  minimized, then most recently used (z-order). Program-name match beats a title match.
- **Always offered** on Windows in all modes unless the caller turns the tool off (`_screen_guide_offered`).
- **Bring the app forward**: `WindowTarget.bring_forward` restores a minimized app and uses `AttachThreadInput` +
  `SetForegroundWindow`; the old "click the app" step remains only as a fallback when Windows still refuses.
- **Plan shown** in the guide dock (numbered, ✓ done, ▶ current).
- **OCR language**: with English labels the window is read in the user's Windows language first; if most text is
  non-English (e.g. a Chinese Paint.NET) that reading is used, otherwise the English engine reads it
  (`mostly_localized`). This was the real cause of "it can't find anything".
- **Icon/hotkey target window**: `_win_find_external_context_window` now skips minimized, cloaked, always-on-top,
  tool windows, and prefers the app on the same monitor as OpenWand's window. (Before, an always-on-top Claude
  window was picked, so the guide was never offered.) Note this also decides paste-back/rewrite targets.
- **Logs** in the supervisor console: `screen guide default app`, `screen guide app: ...`, `screen guide app not
  found`, and native-host tracebacks for window checks.

### Not verified on Windows yet (Linux sandbox could not run them)

Run on Windows: `.venv\Scripts\python.exe -m pytest tests/test_screen_guide.py tests/test_windows_screen_guide.py -q`
(the `windows_qt` overlay tests and `bring_forward` are Windows-only). In the Linux sandbox 655 related tests
passed; `test_reading_a_window_loads_no_heavy_native_module...` fails there only because `libEGL` is missing.

### Known gaps / follow-ups

- Release notes `docs/releases/0.13.0.md` still say Screen Guide is unavailable with ChatGPT/Claude Agent.
- Resolved: the guide no longer has its own model call (`brain.screen_guide.resolve`/`replan` are gone). When a
  step can't be found, or on Replan, it sends a `[Screen guide]` message with the window's text into the chat it
  came from, and the same chat AI answers by calling `show_screen_guide` again, which updates the running guide.

## How this handoff works

- This file and `scripts/speed_bench.py` are on the `dev` branch. Start by reading this file, then run the
  benchmark on Windows and iterate on the results.
- The previous session ran in a Linux sandbox that could not run Windows programs or reach the user's keys, so it
  could not benchmark. A session running directly on Windows can.

## Next task: replies within 3 seconds

User goal: first real answer text within **3 s** (the console's "first reply chunk after 0.12s" is only the
"Claude is working..." placeholder). Observed now: Claude Agent turns take 14.5-23.6 s in total.

Likely causes found in code:
- Claude Agent spawns a new `claude.exe` per turn (`query()` in `run_claude`); Codex keeps one app-server.
- `setting_sources=None` loads all user/project Claude settings, plugins and MCP servers every turn.
- Default Claude Code tools + coding-oriented behaviour; `OPENWAND_CLAUDE_REASONING_EFFORT` and
  `OPENWAND_CODEX_REASONING_EFFORT` default to `high`, thinking adaptive; `CHAT_REASONING_EFFORT` default `high`.
- Gemini thinking is not limited; `PRIVACY_REVIEW_BEFORE_SEND=True`.

Benchmark: `scripts/speed_bench.py` (run on Windows from the repo root:
`.venv\Scripts\python.exe scripts\speed_bench.py`, or `... openwand` / `... claude` for one suite). Results go to
`.tmp/speed_bench_out.txt`. Variants: Gemini reasoning high/low/none; Claude C1 current, C2 no settings, C3 lean
(no settings/tools/custom short system prompt), C4 lean + effort low + no thinking, C5 + haiku, C6/C7 persistent
`ClaudeSDKClient` (connect once, 3 turns). Iterate: pick what reaches < 3 s first-text, then implement it in
`run_claude` (likely a persistent `ClaudeSDKClient` per conversation + lean options), and lower default efforts.

## Screen Guide flow redesign discussed (not built)

The user expected: decide → OCR → give OCR to the model → plan. Today the model plans labels blind, then OCR.
Options discussed: (C, recommended, no extra memory) two-phase tool: model names the app, OpenWand returns the
window's OCR text, model plans with real labels; per-step fallback uses the active mode's model.
(A) Jeff, a 0.8B local decision model trialled in `private/jeff_trial` (~1.7 GB, too big to keep resident; could
load on demand). OpenRouter's Auto Router decision model runs server-side only, so it can't be used for this.
