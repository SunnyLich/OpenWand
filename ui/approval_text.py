"""What OpenWand's windows say when something waits for the user's approval."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ui.i18n import t

_SHORT_PREVIEW_CHARS = 240


@dataclass(frozen=True)
class ApprovalText:
    """One request, in words that fit what is being asked."""

    question: str  # what the buttons answer
    lines: list[str]  # who wants what, why, and where
    preview: str  # the command, the change, the plan, or what a tool is given
    counts_lines: bool  # the preview is a change, which the bubble sums up instead of showing

    def for_bubble(self) -> str:
        """The request in a few lines. The chat window shows the whole of it."""
        preview = "" if self.counts_lines else self.preview
        if len(preview) > _SHORT_PREVIEW_CHARS:
            preview = preview[:_SHORT_PREVIEW_CHARS].rstrip() + "…"
        return "\n".join([*self.lines, *([preview] if preview else []), self.question])


def approval_text(request: dict[str, Any]) -> ApprovalText:
    """Put a request from an agent, or from one of OpenWand's own file tools, into words."""
    details = request.get("details") if isinstance(request.get("details"), dict) else {}
    kind = str(request.get("kind") or "")
    asker = str(request.get("asker") or "OpenWand")
    action = str(request.get("action") or "file edit")
    path = str(request.get("path") or details.get("path") or "").strip()
    reason = str(details.get("reason") or "").strip()
    preview = str(request.get("diff") or details.get("diff") or "").strip()

    if kind == "command":
        question = t("Run this command?")
        lines = [t("{name} wants to run a command.").format(name=asker)]
    elif kind == "permission":
        question = t("Allow this access?")
        lines = [t("{name} wants more access.").format(name=asker)]
    elif kind == "tool":
        question = t("Allow this tool?")
        lines = [t("{name} wants to use {tool}.").format(name=asker, tool=action)]
    elif kind == "plan":
        question = t("Carry out this plan?")
        lines = [t("{name} wants to carry out its plan.").format(name=asker)]
    elif kind == "file_change":
        question = t("Approve this file change?")
        lines = [t("{name} wants to change files.").format(name=asker)]
    else:
        question = t("Approve this file change?")
        lines = [
            t("OpenWand wants permission to modify a local file."),
            t("Why: Files is set to ask before write, so OpenWand needs approval before changing disk."),
            f"{t('Tool:')} {action}",
        ]
    if reason:
        lines.append(t("Why: {reason}").format(reason=reason))
    if path:
        lines.append(f"{t('Folder:') if kind in {'command', 'permission'} else t('Target:')} {path}")

    changes_files = kind in {"", "file_change"}
    if "old_chars" in details or "new_chars" in details:
        lines.append(
            t("Change: replace {old} chars with {new} chars").format(
                old=int(details.get("old_chars") or 0),
                new=int(details.get("new_chars") or 0),
            )
        )
    elif "chars" in details:
        template = "Change: overwrite file with {chars} chars" if details.get("exists") else "Change: create file with {chars} chars"
        lines.append(t(template).format(chars=int(details.get("chars") or 0)))
    if changes_files and preview:
        added = sum(1 for line in preview.splitlines() if line.startswith("+") and not line.startswith("+++"))
        removed = sum(1 for line in preview.splitlines() if line.startswith("-") and not line.startswith("---"))
        lines.append(t("Diff: +{added} -{removed} lines").format(added=added, removed=removed))
    return ApprovalText(question, lines, preview, counts_lines=changes_files)
