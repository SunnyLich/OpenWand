"""Shared plan validation and label matching for the screen guide."""
from __future__ import annotations

import json
import unicodedata
from typing import TypedDict

TOOL_NAME = "show_screen_guide"
MAX_STEPS = 8
MAX_LABELS = 5
MAX_ROWS = 240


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
    steps: list[GuideStep], rows: list[str], step: int, *, returning: bool, dialog: bool,
) -> dict[str, int | bool]:
    """Choose a unique, whole label. Let the model disambiguate duplicate labels."""
    positions: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        positions.setdefault(label_key(row), []).append(index)
    if returning and dialog and len(matches := positions.get("cancel", [])) == 1:
        return {"row": matches[0], "step": step, "advance": False}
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
    return json.dumps({
        "status": "requested",
        "message": "OpenWand will look for each control as it becomes visible. The user performs the clicks.",
        "_openwand_ui_request": {"action": TOOL_NAME, "steps": steps},
    }, ensure_ascii=False)
