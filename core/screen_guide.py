"""Shared plan validation and label matching for the screen guide."""
from __future__ import annotations

import functools
import json
import re
import sys
import unicodedata
from collections.abc import Sequence
from typing import TypedDict

TOOL_NAME = "show_screen_guide"
MAX_STEPS = 8
MAX_LABELS = 5
MAX_INSTRUCTION = 120
MAX_LABEL = 60
MAX_ROWS = 240

# What the guide's start request can report back to the model. The tool result
# repeats the user's decision, so the reply never claims a guide that is not on
# screen.
STARTED = "started"
CANCELLED = "cancelled"
UNAVAILABLE = "unavailable"
REPLACED = "replaced"
APP_NOT_FOUND = "app_not_found"
# When the running guide asked the AI in the chat, a new call updates its steps.
UPDATED = "updated"
ENDED = "ended"
MAX_APP_NAME = 80
MAX_OPEN_APPS = 20
_OUTCOME_MESSAGES = {
    STARTED: (
        "The screen guide is now on screen. OpenWand highlights each control as it becomes visible "
        "and the user does every click. Do not say any step is already done."
    ),
    CANCELLED: (
        "The user cancelled the screen guide, so nothing is on screen. "
        "Do not say a guide started. Offer written steps instead."
    ),
    UNAVAILABLE: (
        "The screen guide could not start: the app window may have closed, or OpenWand got no answer in time. "
        "Nothing is on screen. Do not say a guide started. Offer written steps instead."
    ),
    REPLACED: (
        "The screen guide did not start because this reply was stopped or a newer message replaced it. "
        "Nothing is on screen. Do not say a guide started, and do not say the user cancelled it."
    ),
    UPDATED: (
        "The running screen guide now uses these steps and shows the first of them. "
        "The user does every click. Do not say any step is already done."
    ),
    ENDED: (
        "The user already ended the screen guide, so nothing is on screen and these steps were not used. "
        "Do not start another guide unless the user asks."
    ),
    APP_NOT_FOUND: (
        "The screen guide did not start: no open app matched. Nothing is on screen. "
        "open_apps lists the open programs' names (window titles stay private). "
        "If one of them is the app the user means, call the tool again with that name as app. "
        "Otherwise ask the user to open the app, or offer written steps."
    ),
}


class GuideStep(TypedDict):
    instruction: str
    labels: list[str]


def check_plan(value: object) -> tuple[list[GuideStep], str]:
    """The plan's steps, or no steps and what is wrong with it, in words the model can act on."""
    if not isinstance(value, list) or not value:
        return [], "steps must be a list with at least one step."
    if len(value) > MAX_STEPS:
        return [], f"Too many steps: {len(value)}. Use at most {MAX_STEPS}."
    steps: list[GuideStep] = []
    for number, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            return [], f"Step {number} must be an object with instruction and labels."
        instruction = item.get("instruction")
        labels = item.get("labels")
        if not isinstance(instruction, str) or not isinstance(labels, list):
            return [], f"Step {number} needs an instruction (text) and labels (a list of text)."
        instruction = " ".join(instruction.split())
        labels = [" ".join(label.split()) for label in labels if isinstance(label, str)]
        if not instruction:
            return [], f"Step {number} has an empty instruction."
        if len(instruction) > MAX_INSTRUCTION:
            return [], f"Step {number}'s instruction is longer than {MAX_INSTRUCTION} characters."
        if not labels:
            return [], f"Step {number} has no labels. Give the text shown on the control to click."
        if len(labels) > MAX_LABELS:
            return [], f"Step {number} has more than {MAX_LABELS} labels."
        for label in labels:
            if len(label) > MAX_LABEL:
                return [], f"Step {number} has a label longer than {MAX_LABEL} characters."
            if not label_key(label):
                return [], f"Step {number} has a label with no text in it."
        steps.append({"instruction": instruction, "labels": labels})
    return steps, ""


def read_plan(value: object) -> list[GuideStep]:
    return check_plan(value)[0]


def label_key(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    key = " ".join(text.replace("&", "").strip(" .…:›»>▸").split())
    # Common Windows OCR substitutions on small File and Edit menus.
    return {"flle": "file", "fi1e": "file", "edlt": "edit"}.get(key, key)


# A keyboard shortcut written after a menu item's name: "Save As...  Ctrl+Shift+S", "Rename F2".
_SHORTCUT = re.compile(
    r"\s+(?:(?:(?:ctrl|control|strg|alt|shift|win|cmd|option)\s*\+\s*)+\S+|f\d{1,2}|del|delete|ins)$",
)
# Characters Windows' text reader mixes up on small labels: l I 1, O 0, and "rn" for "m".
_LOOKALIKES = str.maketrans({"i": "l", "1": "l", "0": "o"})
_AMBIGUOUS = -1


def match_keys(text: str) -> tuple[str, str, str, str]:
    """A label in four forms, from exact to forgiving, for matching what the plan says to what is on screen.

    The whole label; the label without a keyboard shortcut after it; that
    with spaces and punctuation dropped ("Save As…", "Save as..." and
    "SaveAs" are one control); and that with look-alike characters made the
    same. A plan is written before the app is seen, and a window is read from
    pixels, so the two rarely agree to the letter. A label is still never
    matched to a longer one: "Save" does not match "Save As".
    """
    exact = label_key(text)
    trimmed = label_key(_SHORTCUT.sub("", " ".join(unicodedata.normalize("NFKC", text).casefold().split())))
    loose = "".join(char for char in trimmed if char.isalnum())
    return exact, trimmed, loose, loose.translate(_LOOKALIKES).replace("rn", "m")


def planned_label(labels: Sequence[str], found: str) -> str:
    """The plan's own label for the control found on screen as ``found``, or "" when none of them match."""
    shown = match_keys(found)
    # From exact to forgiving, so a label that fits better wins over one listed first.
    for form, text in enumerate(shown):
        for label in labels:
            if text and match_keys(label)[form] == text:
                return label
    return ""


def names_on_screen(steps: object, shown: str) -> list[str]:
    """What to call each step's control, when the app shows ``shown`` for step 1.

    A plan gives each label in two languages, as the app's is not known yet.
    The first step found tells them apart, when one is in Latin letters and the
    other isn't. A step with no label like it has no name here.
    """
    plan = read_plan(steps)
    if not plan or shown not in plan[0]["labels"]:
        return []

    def latin(label: str) -> bool:
        return all(ord(char) < 0x250 for char in label if char.isalpha())

    same = [next((label for label in step["labels"] if latin(label) == latin(shown)), "") for step in plan[1:]]
    return [shown, *same]


class _Rows:
    """The labels read from a window, ready to be looked up by a plan's label."""

    def __init__(self, rows: Sequence[str], boxes: Sequence[Sequence[int]] | None = None, *, dialog: bool = False):
        self.forms: tuple[dict[str, list[int]], ...] = ({}, {}, {}, {})
        for index, row in enumerate(rows):
            for form, key in zip(self.forms, match_keys(row), strict=True):
                if key:
                    form.setdefault(key, []).append(index)
        self.boxes = boxes if boxes is not None and len(boxes) == len(rows) else None
        self.dialog = dialog

    def find(self, label: str) -> int | None:
        """The row for a label, None when it is not there, or _AMBIGUOUS when several rows match and nothing tells them apart."""
        for form, key in zip(self.forms, match_keys(label), strict=True):
            matches = form.get(key) if key else None
            if matches:
                return self._pick(matches)
        return None

    def _pick(self, matches: list[int]) -> int:
        if len(matches) == 1:
            return matches[0]
        if self.boxes is None:
            return _AMBIGUOUS
        boxes = self.boxes
        if self.dialog:
            # A dialog's buttons are along its bottom edge; its title and fields are above.
            return max(matches, key=lambda index: (boxes[index][1], boxes[index][0]))
        # Menus, tabs and toolbars are at the top of a window, before the content that may repeat their words.
        return min(matches, key=lambda index: (boxes[index][1], boxes[index][0]))


def find_label(
    rows: Sequence[str], label: str, *, boxes: Sequence[Sequence[int]] | None = None, dialog: bool = False,
) -> int | None:
    """The row that shows this label, matched as forgivingly as a plan's label; None when it isn't there."""
    row = _Rows(rows, boxes, dialog=dialog).find(label)
    return None if row is None or row == _AMBIGUOUS else row


def local_target(
    steps: list[GuideStep],
    rows: list[str],
    step: int,
    *,
    dialog: bool,
    previous: list[str] | None = None,
    boxes: Sequence[Sequence[int]] | None = None,
) -> dict[str, int | bool]:
    """Find the step's control among the labels on screen, without asking a model.

    Labels are matched forgivingly (see match_keys). ``boxes`` are the rows'
    positions as (left, top, right, bottom): with them, a label that appears
    more than once is settled by where it is; without them it is left to the
    model.

    ``previous`` holds the labels read before the user's last click or key. A
    click can activate a control outside its text, such as a button's edge or
    icon. When the next step's label has newly appeared since then, that click
    did its job, so the guide moves on instead of highlighting the same step.
    Not when this step's label has only just appeared as well: a dialog opened
    with both, and the user can't have done this step yet.

    And when this step's label was there before the user's last click or key
    and is gone now (its menu closed), the guide points at the nearest earlier
    step that is on screen, with advance false: clicking that brings it back.
    """
    found = _Rows(rows, boxes, dialog=dialog)
    before = _Rows(previous) if previous is not None else None

    def shown(labels: list[str], on_screen: _Rows) -> bool:
        return any(on_screen.find(label) is not None for label in labels)

    labels = steps[step]["labels"]
    just_appeared = before is not None and shown(labels, found) and not shown(labels, before)
    if before is not None and not just_appeared and step + 1 < len(steps):
        for label in steps[step + 1]["labels"]:
            if before.find(label) is None and (row := found.find(label)) is not None and row != _AMBIGUOUS:
                return {"row": row, "step": step + 1, "advance": True}
    for label in labels:
        row = found.find(label)
        if row == _AMBIGUOUS:
            return {}
        if row is not None:
            return {"row": row, "step": step, "advance": True}
    if before is not None and shown(labels, before):
        for candidate in range(step - 1, -1, -1):
            for label in steps[candidate]["labels"]:
                row = found.find(label)
                if row is not None and row != _AMBIGUOUS:
                    return {"row": row, "step": step, "advance": False}
    return {}


def question_context(kind: str, steps: object, step: int, rows: object, *, dialog: bool = False) -> str:
    """What the running guide tells the AI in the chat when it asks for steps.

    ``kind`` is "find" (the step's control isn't on screen) or "replan" (the user
    pressed Replan). The AI answers by calling the guide tool again.
    """
    plan = read_plan(steps)
    lines = ["[Screen guide]"]
    if plan:
        lines.append(f"The guide's plan; the user is on step {step + 1}:")
        lines.extend(
            f"{number}. {item['instruction']} (labels: {' | '.join(item['labels'])})"
            for number, item in enumerate(plan, 1)
        )
    texts = [" ".join(str(text).split())[:MAX_LABEL] for text in (rows or []) if isinstance(text, str)]
    texts = [text for text in texts if text][:MAX_ROWS]
    where = "the dialog in front" if dialog else "the app's window"
    lines.append("")
    lines.append(f"Text read from {where} just now, top to bottom:" if texts else f"No text could be read from {where}.")
    lines.extend(texts)
    lines.append("")
    if kind == "replan":
        lines.append(f"Call {TOOL_NAME} again with a new plan from the screen as it is now, starting with its first step.")
    else:
        lines.append(
            f"Step {step + 1}'s control isn't on screen as planned. Call {TOOL_NAME} again with the steps "
            f"from step {step + 1} on. If something must be opened first, make that the first step."
        )
    lines.append(
        "Use labels exactly as they appear in the text above. The guide is on screen and the user is waiting, "
        "so keep any written reply to one short sentence."
    )
    return "\n".join(lines)


def read_apps(value: object) -> list[str]:
    """The open programs offered to the model this turn: short names, no duplicates."""
    apps: list[str] = []
    for item in value if isinstance(value, list) else []:
        name = read_app(item)
        if name and name.casefold() not in {app.casefold() for app in apps}:
            apps.append(name)
    return apps[:MAX_OPEN_APPS]


@functools.cache
def display_language() -> str:
    """The Windows display language's tag, such as zh-TW; "" when it can't be told."""
    if sys.platform != "win32":
        return ""
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        buffer = ctypes.create_unicode_buffer(85)
        if kernel32.LCIDToLocaleName(kernel32.GetUserDefaultUILanguage(), buffer, len(buffer), 0):
            return buffer.value
    except (AttributeError, OSError):
        pass
    return ""


def language_note(language: str) -> str:
    """What the guide tool tells the model about the display language, for labels it has to guess.

    Nothing for English: the labels are already written in it. Only the
    language's tag is sent, never anything from the screen.
    """
    if not language or language.lower().startswith("en"):
        return ""
    return (
        f" The user's Windows display language is {language}: apps on this PC often show their labels in it, "
        "so give each label in that language first, with the English label as an alternative. "
        "An app can still be in English, and you can't tell before the guide starts. So in instructions and in "
        "your reply, name controls in the language the user writes in, until the tool's result says what the app shows."
    )


def with_open_apps(description: str, input_schema: dict, apps: object) -> tuple[str, dict]:
    """The guide tool's description and schema with this turn's open programs as the choices for app.

    The model picks one instead of guessing a name. Only program names are
    listed: window titles can hold private text and never leave the PC. They
    are sorted by name, not by recent use: tools come first in a prompt, so a
    list that changed order with every window switch would stop the provider
    reusing its cached prompt.
    """
    names = sorted(read_apps(apps), key=str.casefold)
    if not names:
        return description, input_schema
    schema = json.loads(json.dumps(input_schema))
    app = dict((schema.get("properties") or {}).get("app") or {"type": "string"})
    app["enum"] = names
    app["description"] = (
        "The open program to guide, from this list. Omit for the app the user was using. "
        "When a program has several windows, OpenWand uses the one the user used last."
    )
    schema.setdefault("properties", {})["app"] = app
    return f"{description} Open programs now: {', '.join(names)}.", schema


def read_app(value: object) -> str:
    """The app the model named for the guide, or "" for the app the user was using."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:MAX_APP_NAME]


def guide_request(args: dict) -> dict | None:
    """The UI request for a valid plan: its steps and, when named, the app to guide."""
    steps = read_plan((args or {}).get("steps"))
    if not steps:
        return None
    request: dict = {"action": TOOL_NAME, "steps": steps}
    if app := read_app((args or {}).get("app")):
        request["app"] = app
    return request


def invalid_plan(args: dict) -> dict:
    """The result for a plan that can't be used, saying what to change."""
    problem = check_plan((args or {}).get("steps"))[1] or "Provide short steps with likely UI labels."
    return {"status": "invalid_plan", "message": f"{problem} Fix the plan and call the tool again."}


def execute_tool(args: dict) -> str:
    request = guide_request(args)
    if request is None:
        return json.dumps(invalid_plan(args))
    # The tool loop replaces this provisional status with the user's decision
    # (see tool_outcome); it never reaches the model as "requested".
    return json.dumps({
        "status": "requested",
        "message": "Waiting for the user to start the screen guide.",
        "_openwand_ui_request": request,
    }, ensure_ascii=False)


def tool_outcome(response: object) -> dict:
    """Turn the UI's answer into the result the model reads."""
    status = response.get("status") if isinstance(response, dict) else None
    if status not in _OUTCOME_MESSAGES:
        status = UNAVAILABLE
    outcome: dict = {"status": status, "message": _OUTCOME_MESSAGES[status]}
    names = response.get("names") if isinstance(response, dict) else None
    names = [name[:MAX_LABEL] if isinstance(name, str) else "" for name in names or []][:MAX_STEPS]
    if status == STARTED and any(names):
        # The plan guesses the labels' language before the app is seen. These are the plan's
        # own labels, never other text from the window.
        listed = ", ".join(
            f"step {number} is {json.dumps(name, ensure_ascii=False)}" for number, name in enumerate(names, 1) if name
        )
        outcome["message"] += (
            f" The guide found the app's own wording: {listed}. If your reply names a control, "
            "use exactly that name, even if the Windows display language is another one, and no translation of it."
        )
    if status == APP_NOT_FOUND:
        names = response.get("open_apps") if isinstance(response, dict) else None
        outcome["open_apps"] = [
            str(name)[:MAX_APP_NAME] for name in (names or []) if isinstance(name, str) and name.strip()
        ][:MAX_OPEN_APPS]
    return outcome
