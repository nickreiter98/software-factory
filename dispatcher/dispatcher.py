"""The dispatcher loop. M2: one issue at a time, opens PRs, never merges."""

from __future__ import annotations

import argparse
import sys
import time
import traceback
from typing import Any

from .build import publish, run_sandbox
from .config import Config
from .github import GitHubAPI
from .state import State

TASK_TEMPLATE = """Task from GitHub issue #{number}: {title}

{body}

Rules:
- Make only the change this issue describes.
- Add or update tests for it.
- Do not change CI files, dependency files, or anything under sandbox/ or dispatcher/.
- When done, reply with one line saying what you changed.
"""


def tick(cfg: Config, gh: GitHubAPI, state: State) -> str:
    if cfg.pause_file.exists():
        return "paused"
    _update_ci(cfg, gh, state)
    for issue in sorted(gh.list_issues(cfg.label), key=lambda i: i["number"]):
        number = issue["number"]
        labels = {label["name"] for label in issue.get("labels", [])}
        if cfg.hold_label in labels or state.get(number) is not None:
            continue
        _process(cfg, gh, state, issue)
        return f"processed #{number}"
    return "idle"


def _process(cfg: Config, gh: GitHubAPI, state: State, issue: dict[str, Any]) -> None:
    number, title = issue["number"], issue["title"]
    state.set(number, "building")
    try:
        base_sha = gh.branch_sha(cfg.base_branch)
        task = TASK_TEMPLATE.format(number=number, title=title, body=issue.get("body") or "")
        built = run_sandbox(cfg, number, base_sha, task)
        if not built.patch.strip():
            state.set(number, "failed", note="agent made no change")
            gh.comment(number, "The factory built nothing for this issue. A human should look at it.")
            return
        if built.held_paths:
            paths = ", ".join(f"`{p}`" for p in built.held_paths)
            state.set(number, "hold", note=f"protected paths: {paths}")
            gh.comment(number, f"Held for human review: the change touches protected paths {paths}.")
            return
        branch = f"factory/{number}"
        head_sha = publish(cfg, number, branch, base_sha, built.patch, title)
        body = f"Refs #{number}. Built by the factory; CI decides, a human merges."
        pr = gh.create_pr(branch, cfg.base_branch, title, body)
        state.set(number, "pr_open", branch=branch, pr=pr["number"], head_sha=head_sha)
        gh.comment(number, f"Opened PR #{pr['number']}. CI is running; a human merges.")
    except Exception as exc:  # noqa: BLE001 - any failure is recorded, not retried silently
        state.set(number, "failed", note=f"{type(exc).__name__}: {exc}")
        gh.comment(number, "The factory failed on this issue. See the dispatcher log.")
        traceback.print_exc()


def _update_ci(cfg: Config, gh: GitHubAPI, state: State) -> None:
    for row in state.with_status("pr_open"):
        runs = [r for r in gh.check_runs(row["head_sha"]) if r["name"] == "ci"]
        if not runs or runs[0]["status"] != "completed":
            continue
        ok = runs[0]["conclusion"] == "success"
        status = "ci_green" if ok else "ci_failed"
        state.set(row["number"], status)
        verdict = "CI passed. A human merges." if ok else "CI failed. A human decides what happens next."
        gh.comment(row["number"], f"PR #{row['pr']}: {verdict}")


def recover(state: State, gh: GitHubAPI) -> None:
    # A run that was building when the Pi stopped never finished: record it and tell the issue.
    for row in state.with_status("building"):
        state.set(row["number"], "failed", note="interrupted by a restart")
        gh.comment(row["number"], "The factory was interrupted on this issue. A human should retry it.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dispatcher")
    parser.add_argument("command", choices=["run", "once", "status"])
    args = parser.parse_args(argv)

    cfg = Config.from_env()
    state = State(cfg.state_db)
    if args.command == "status":
        for row in state.all():
            print(row["number"], row["status"], row["pr"] or "-", row["note"] or "")
        return 0

    gh = _client(cfg)
    recover(state, gh)
    while True:
        print(tick(cfg, gh, state), flush=True)
        if args.command == "once":
            return 0
        time.sleep(cfg.poll_s)


def _client(cfg: Config) -> GitHubAPI:
    from .github import GitHub

    return GitHub(cfg.repo, cfg.token, cfg.api_base)


if __name__ == "__main__":
    sys.exit(main())
