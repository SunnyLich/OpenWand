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
APP_NOT_FOUND = "app_not_found"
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
        "The screen guide could not start because the app window is no longer available. "
        "Nothing is on screen. Do not say a guide started. Offer written steps instead."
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


def read_apps(value: object) -> list[str]:
    """The open programs offered to the model this turn: short names, no duplicates."""
    apps: list[str] = []
    for item in value if isinstance(value, list) else []:
        name = read_app(item)
        if name and name.casefold() not in {app.casefold() for app in apps}:
            apps.append(name)
    return apps[:MAX_OPEN_APPS]


def with_open_apps(description: str, input_schema: dict, apps: object) -> tuple[str, dict]:
    """The guide tool's description and schema with this turn's open programs as the choices for app.

    The model picks one instead of guessing a name. Only program names are
    listed: window titles can hold private text and never leave the PC.
    """
    names = read_apps(apps)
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


def execute_tool(args: dict) -> str:
    request = guide_request(args)
    if request is None:
        return json.dumps({"status": "invalid_plan", "message": "Provide short steps with likely UI labels."})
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
    if status == APP_NOT_FOUND:
        names = response.get("open_apps") if isinstance(response, dict) else None
        outcome["open_apps"] = [
            str(name)[:MAX_APP_NAME] for name in (names or []) if isinstance(name, str) and name.strip()
        ][:MAX_OPEN_APPS]
    return outcome
