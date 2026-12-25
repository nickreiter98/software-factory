"""What the Claude agents are asked (spec check, review) and how their answers are read.

Every comment the factory posts starts with FACTORY_PREFIX. Anything else on an issue is a human's
comment and counts as part of the conversation.
"""

from __future__ import annotations

from typing import Any

FACTORY_PREFIX = "**Factory:** "


def is_human(comment: dict[str, Any]) -> bool:
    return not str(comment.get("body", "")).startswith(FACTORY_PREFIX)


def conversation(comments: list[dict[str, Any]]) -> str:
    """The human comments on an issue, oldest first, as plain text."""
    return "\n\n".join(str(c["body"]) for c in comments if is_human(c))


def diff_text(files: list[dict[str, Any]]) -> str:
    parts = []
    for f in files:
        parts.append(f"--- {f['filename']}\n{f.get('patch') or '(no diff text available)'}")
    return "\n".join(parts)


def spec_prompt(number: int, title: str, body: str, comments: str) -> str:
    return f"""SPEC CHECK for GitHub issue #{number}: {title}

You are checking this issue before a coding agent builds it. Do not change any files.
The repository is your current directory. Look at the files the issue names, so you can tell whether
it is specific enough to build: what to change, where, and how to check it. Ask only if the issue
and the repository together still leave out something a coder must know. Do not ask about things
the repository already answers.
End your answer with one line, exactly one of:
READY
QUESTION: <the one question you need answered>

Issue:
{body or "(no description)"}

Comments from people on the issue:
{comments or "(none)"}
"""


def review_prompt(number: int, title: str, body: str, diff: str) -> str:
    return f"""REVIEW of the change for GitHub issue #{number}: {title}

Check the diff below against the issue. Do not change any files. Reject if the diff does something the
issue did not ask for, leaves out something it asked for, breaks or removes tests, or changes CI files,
dependencies or the factory itself. Do not reject for style alone.
Put the reasons above the last line, one per bullet, so a coding agent can fix them.
End your answer with one line, exactly one of:
VERDICT: APPROVE
VERDICT: REJECT

Issue:
{body or "(no description)"}

Diff:
{diff or "(empty)"}
"""


def parse_spec(log: str) -> tuple[bool, str]:
    """Returns (ready, question). An unclear answer is a question, never a silent pass."""
    for line in reversed([ln.strip() for ln in log.splitlines()]):
        if line == "READY":
            return True, ""
        if line.startswith("QUESTION:"):
            return False, line[len("QUESTION:") :].strip() or "Can you add more detail to the issue?"
    return False, "The spec check gave no clear answer. Could you restate what should change, and where?"


def parse_verdict(log: str) -> tuple[bool, str]:
    """Returns (approved, notes). No verdict counts as a rejection."""
    lines = log.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i].strip()
        if line.startswith("VERDICT:"):
            approved = line == "VERDICT: APPROVE"
            notes = "\n".join(lines[:i]).strip()
            if not approved and not notes:
                notes = "The review rejected the change without giving reasons."
            return approved, notes
    return False, "The review gave no verdict. The change needs a check against the issue."
