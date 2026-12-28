"""The one converter between OpenWand and the agent programs it runs.

Codex and Claude Code both stop to ask the user something: may I run this, may I
change that file, which one do you want? Each puts it in its own words. Its
adapter turns those words into a ``HarnessRequest`` and hands it to
``HarnessTurn.ask``, then turns the ``HarnessAnswer`` back into the program's own
words. Everything in between is decided here, once, so it is the same for every
program.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from core.stop_signal import StopSignal, current_stop_signal

if TYPE_CHECKING:
    from core.harness_clients.base import EventCallback

log = logging.getLogger("openwand.harness")

RequestKind = Literal["command", "file_change", "plan", "permission", "tool", "user_input", "mcp_elicitation"]
# Shows a request in one of OpenWand's windows and waits for what the user does there.
AskUser = Callable[[dict[str, Any]], bool | dict[str, Any]]

_CHANGES = frozenset({"command", "file_change", "plan"})


@dataclass(frozen=True)
class HarnessRequest:
    """What an agent needs from the user before it goes on."""

    kind: RequestKind
    asker: str  # by the name the user knows: "ChatGPT" or "Claude"
    action: str  # what it wants to do, or the tool it wants to use
    path: str = ""
    preview: str = ""  # the command, the change as a diff, or what the tool is given
    details: dict[str, Any] = field(default_factory=dict)
    # Each has an id, a question and options, and says isOther, isSecret and multiSelect.
    questions: Sequence[dict[str, Any]] = ()
    form: dict[str, Any] = field(default_factory=dict)  # what an MCP server wants filled in

    def for_window(self) -> dict[str, Any]:
        """The request the way OpenWand's windows take it."""
        return {
            "kind": self.kind,
            "asker": self.asker,
            "action": self.action,
            "path": self.path,
            "diff": self.preview,
            "details": self.details,
            "questions": list(self.questions),
            **self.form,
        }


@dataclass(frozen=True)
class HarnessAnswer:
    """What the user decided."""

    approved: bool = False
    stopped: bool = False  # they stopped the whole question instead
    feedback: str = ""  # what they typed that they want instead
    refusal: str = "The user declined this in OpenWand."  # why the agent may not go on, told to the agent
    answers: dict[str, list[str]] = field(default_factory=dict)  # per question id, what they chose or typed
    content: Any = None  # the filled-in form
    meta: Any = None
    scope: str = "turn"

    @classmethod
    def from_window(cls, response: object) -> HarnessAnswer:
        """Read what one of OpenWand's windows returned."""
        if not isinstance(response, dict):
            return cls(approved=bool(response))
        feedback = str(response.get("feedback") or "").strip()
        given = response.get("answers") if isinstance(response.get("answers"), dict) else {}
        return cls(
            approved=bool(response.get("approved")),
            feedback=feedback,
            refusal=f"{cls.refusal} They want this instead: {feedback}" if feedback else cls.refusal,
            answers={
                str(question): [str(value) for value in answer.get("answers") or []]
                for question, answer in given.items()
                if isinstance(answer, dict)
            },
            content=response.get("content"),
            meta=response.get("_meta"),
            scope="session" if response.get("scope") == "session" else "turn",
        )


@dataclass
class HarnessTurn:
    """Everything OpenWand gives an agent for one question.

    Each adapter gets the whole of it, so a feature can't reach one agent and
    be left out for the next without anyone noticing.
    """

    on_event: EventCallback | None = None
    ask_user: AskUser | None = None
    images: Sequence[str] = ()  # the question's pictures, as local files the caller deletes afterwards
    screen_guide: Callable[[dict], object] | None = None
    screen_guide_apps: Sequence[str] = ()
    stop: StopSignal = field(default_factory=current_stop_signal)
    _one_at_a_time: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def ask(self, request: HarnessRequest, *, read_only: bool = False) -> HarnessAnswer:
        """Put a request to the user and wait for the answer. Anything that goes wrong is a no.

        ``read_only`` is the user's "plan only" setting: changes aren't even offered then.
        """
        if read_only and request.kind in _CHANGES:
            return HarnessAnswer(
                refusal="OpenWand is set to plan only, so nothing may be changed. Give the plan as your answer.",
            )
        with self._one_at_a_time:  # agents that work in parallel would open one window over another
            answer = HarnessAnswer(refusal="OpenWand can't ask the user now, so this isn't allowed.")
            if self.ask_user is not None and not self.stop.stopped:
                try:
                    answer = HarnessAnswer.from_window(self.ask_user(request.for_window()))
                except Exception:
                    log.exception("could not ask the user about %s", request.action)
        if self.stop.stopped:
            return HarnessAnswer(stopped=True, refusal="The user stopped this question.")
        return answer
