"""Shared plan validation and label matching for the screen guide."""
from __future__ import annotations

import json
import unicodedata
from typing import TypedDict

TOOL_NAME = "show_screen_guide"
MAX_STEPS = 8
MAX_LABELS = 5
MAX_ROWS = 240

# What the guide's start request can report back to the model. The tool result
# repeats the user's decision, so the reply never claims a guide that is not on
# screen.
STARTED = "started"
CANCELLED = "cancelled"
UNAVAILABLE = "unavailable"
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
        "The screen guide could not start because the app window is no longer available or in front. "
        "Nothing is on screen. Do not say a guide started. Offer written steps instead."
    ),
}


class GuideStep(TypedDict):
    instruction: str
    labels: list[str]


def read_plan(value: object) -> list[GuideStep]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_STEPS:
        return []
    steps: list[GuideStep] = []
    for item in value:
        if not isinstance(item, dict):
            return []
        instruction = item.get("instruction")
        labels = item.get("labels")
        if not isinstance(instruction, str) or not isinstance(labels, list):
            return []
        instruction = " ".join(instruction.split())
        labels = [" ".join(label.split()) for label in labels if isinstance(label, str)]
        if not 1 <= len(instruction) <= 120 or not 1 <= len(labels) <= MAX_LABELS:
            return []
        if any(len(label) > 60 or not label_key(label) for label in labels):
            return []
        steps.append({"instruction": instruction, "labels": labels})
    return steps


def label_key(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    key = " ".join(text.replace("&", "").strip(" .…:›»>▸").split())
    # Common Windows OCR substitutions on small File and Edit menus.
    return {"flle": "file", "fi1e": "file", "edlt": "edit"}.get(key, key)


def local_target(
    steps: list[GuideStep],
    rows: list[str],
    step: int,
    *,
    returning: bool,
    dialog: bool,
    previous: list[str] | None = None,
) -> dict[str, int | bool]:
    """Choose a unique, whole label. Let the model disambiguate duplicate labels.

    ``previous`` holds the labels read before the user's last click or key. A
    click can activate a control outside its text, such as a button's edge or
    icon. When the next step's label has newly appeared since then, that click
    did its job, so the guide moves on instead of highlighting the same step.
    """
    positions: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        positions.setdefault(label_key(row), []).append(index)
    if returning and dialog and len(matches := positions.get("cancel", [])) == 1:
        return {"row": matches[0], "step": step, "advance": False}
    if previous is not None and not returning and step + 1 < len(steps):
        seen = {label_key(row) for row in previous}
        for label in steps[step + 1]["labels"]:
            key = label_key(label)
            if key not in seen and len(matches := positions.get(key, [])) == 1:
                return {"row": matches[0], "step": step + 1, "advance": True}
    first = -1 if returning else step - 1
    for candidate in range(step, first, -1):
        for label in steps[candidate]["labels"]:
            matches = positions.get(label_key(label), [])
            if len(matches) == 1:
                return {"row": matches[0], "step": candidate, "advance": True}
            if len(matches) > 1:
                return {}
    return {}


def model_target(reply: str, *, row_count: int, step: int) -> dict[str, int | bool]:
    """A fallback may select only a row in the latest capture."""
    try:
        value = json.loads(reply)
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    row = value.get("row")
    advance = value.get("advance")
    if type(row) is not int or not 0 <= row < row_count or type(advance) is not bool:
        return {}
    return {"row": row, "step": step, "advance": advance}


def execute_tool(args: dict) -> str:
    steps = read_plan(args.get("steps"))
    if not steps:
        return json.dumps({"status": "invalid_plan", "message": "Provide short steps with likely UI labels."})
    # The tool loop replaces this provisional status with the user's decision
    # (see tool_outcome); it never reaches the model as "requested".
    return json.dumps({
        "status": "requested",
        "message": "Waiting for the user to start the screen guide.",
        "_openwand_ui_request": {"action": TOOL_NAME, "steps": steps},
    }, ensure_ascii=False)


def tool_outcome(response: object) -> dict[str, str]:
    """Turn the UI's answer into the result the model reads."""
    status = response.get("status") if isinstance(response, dict) else None
    if status not in _OUTCOME_MESSAGES:
        status = UNAVAILABLE
    return {"status": status, "message": _OUTCOME_MESSAGES[status]}
