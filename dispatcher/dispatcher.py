"""The dispatcher loop. M5: two slots, usage-limit pause, restart recovery, merge queue (off by default)."""

from __future__ import annotations

import argparse
import fcntl
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .build import publish, run_sandbox, stop_leftovers, usage_limited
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

RETRYABLE = ("queued", "waiting")  # statuses the next tick may start again


@dataclass
class Outcome:
    """What a worker thread produced. Only the main thread touches state and GitHub."""

    number: int
    title: str
    kind: str  # "published", "empty", "held", "waiting"
    branch: str = ""
    head_sha: str = ""
    held: list[str] = field(default_factory=list)


def tick(cfg: Config, gh: GitHubAPI, state: State) -> str:
    if cfg.pause_file.exists():
        return "paused"
    _update_ci(cfg, gh, state)
    merged = _merge_next(cfg, gh, state)
    if _usage_paused(state):
        return "usage-limit pause"
    batch = _next_batch(cfg, gh, state)
    if batch:
        _run_batch(cfg, gh, state, batch)
        return "processed " + ", ".join(f"#{issue['number']}" for issue in batch)
    return f"merged #{merged}" if merged else "idle"


def _next_batch(cfg: Config, gh: GitHubAPI, state: State) -> list[dict[str, Any]]:
    batch: list[dict[str, Any]] = []
    for issue in sorted(gh.list_issues(cfg.label), key=lambda i: i["number"]):
        labels = {label["name"] for label in issue.get("labels", [])}
        row = state.get(issue["number"])
        if cfg.hold_label in labels or (row is not None and row["status"] not in RETRYABLE):
            continue
        batch.append(issue)
        if len(batch) == cfg.slots:
            break
    return batch


def _run_batch(cfg: Config, gh: GitHubAPI, state: State, batch: list[dict[str, Any]]) -> None:
    prepared: list[tuple[dict[str, Any], str, str]] = []
    for issue in batch:
        number = issue["number"]
        state.set(number, "building", attempts=(state.get(number) or {}).get("attempts", 0))
        try:
            base_sha = gh.branch_sha(cfg.base_branch)
            task = TASK_TEMPLATE.format(number=number, title=issue["title"], body=issue.get("body") or "")
            prepared.append((issue, base_sha, task))
        except Exception as exc:  # noqa: BLE001 - any failure is recorded, not retried silently
            _fail(gh, state, number, exc)

    with ThreadPoolExecutor(max_workers=cfg.slots) as pool:
        futures = {
            pool.submit(_build, cfg, issue["number"], issue["title"], base_sha, task): issue
            for issue, base_sha, task in prepared
        }
        for future in as_completed(futures):
            issue = futures[future]
            try:
                _finish(cfg, gh, state, future.result())
            except Exception as exc:  # noqa: BLE001
                _fail(gh, state, issue["number"], exc)


def _build(cfg: Config, number: int, title: str, base_sha: str, task: str) -> Outcome:
    """Runs in a worker thread: sandbox, protected-path check, publish the branch. No state, no GitHub API."""
    built = run_sandbox(cfg, number, base_sha, task)
    if not built.patch.strip():
        if usage_limited(cfg, number):
            return Outcome(number, title, "waiting")
        return Outcome(number, title, "empty")
    if built.held_paths:
        return Outcome(number, title, "held", held=built.held_paths)
    branch = f"factory/{number}"
    head_sha = publish(cfg, number, branch, base_sha, built.patch, title)
    return Outcome(number, title, "published", branch=branch, head_sha=head_sha)


def _finish(cfg: Config, gh: GitHubAPI, state: State, out: Outcome) -> None:
    number = out.number
    if out.kind == "empty":
        state.set(number, "failed", note="agent made no change")
        gh.comment(number, "The factory built nothing for this issue. A human should look at it.")
    elif out.kind == "waiting":
        # The issue is not at fault: keep it queued for a retry and pause new runs.
        state.set(number, "waiting", note="usage limit reached")
        _pause_new_runs(cfg, state)
        gh.comment(number, "The agent hit its usage limit. The factory will retry this issue after a pause.")
    elif out.kind == "held":
        paths = ", ".join(f"`{p}`" for p in out.held)
        state.set(number, "hold", note=f"protected paths: {paths}")
        gh.comment(number, f"Held for human review: the change touches protected paths {paths}.")
    else:
        body = f"Refs #{number}. Built by the factory; CI decides, a human merges."
        pr = gh.create_pr(out.branch, cfg.base_branch, out.title, body)
        state.set(number, "pr_open", branch=out.branch, pr=pr["number"], head_sha=out.head_sha)
        gh.comment(number, f"Opened PR #{pr['number']}. CI is running; a human merges.")


def _fail(gh: GitHubAPI, state: State, number: int, exc: BaseException) -> None:
    state.set(number, "failed", note=f"{type(exc).__name__}: {exc}")
    gh.comment(number, "The factory failed on this issue. See the dispatcher log.")
    traceback.print_exception(exc)


def _pause_new_runs(cfg: Config, state: State) -> None:
    until = datetime.now(UTC).timestamp() + cfg.usage_pause_s
    state.set_meta("paused_until", datetime.fromtimestamp(until, UTC).isoformat(timespec="seconds"))


def _usage_paused(state: State) -> bool:
    value = state.get_meta("paused_until")
    return value is not None and datetime.fromisoformat(value) > datetime.now(UTC)


def _update_ci(cfg: Config, gh: GitHubAPI, state: State) -> None:
    for row in state.with_status("pr_open") + state.with_status("ci_failed"):
        live_head = gh.pull(row["pr"])["head"]["sha"]
        if live_head != row["head_sha"]:
            # A commit was pushed to the PR since its CI ran: the old result no longer applies.
            state.set(row["number"], "pr_open", pr=row["pr"], head_sha=live_head)
            continue
        if row["status"] == "ci_failed":
            continue
        runs = [r for r in gh.check_runs(row["head_sha"]) if r["name"] == "ci"]
        if not runs or runs[0]["status"] != "completed":
            continue
        ok = runs[0]["conclusion"] == "success"
        status = "ci_green" if ok else "ci_failed"
        state.set(row["number"], status, pr=row["pr"], head_sha=row["head_sha"])
        verdict = "CI passed. A human merges." if ok else "CI failed. A human decides what happens next."
        gh.comment(row["number"], f"PR #{row['pr']}: {verdict}")


def _merge_next(cfg: Config, gh: GitHubAPI, state: State) -> int | None:
    """Merge at most one ci_green PR per tick. Off unless cfg.auto_merge is set."""
    if not cfg.auto_merge:
        return None
    for row in sorted(state.with_status("ci_green"), key=lambda r: r["pr"]):
        number, pr, sha = row["number"], row["pr"], row["head_sha"]
        if cfg.hold_label in gh.issue_labels(number):
            continue
        live = gh.pull(pr)
        if live["head"]["sha"] != sha:
            # The PR moved after its CI result: wait for CI on the new head.
            state.set(number, "pr_open", pr=pr, head_sha=live["head"]["sha"])
            return None
        if gh.behind_by(cfg.base_branch, sha) > 0:
            # Strict branch protection requires an up-to-date branch; update it and let CI run again.
            gh.update_branch(pr)
            state.set(number, "pr_open", pr=pr, head_sha=sha, note="branch updated from main; waiting for CI")
            return None
        gh.merge_pr(pr, sha, live["title"])
        state.set(number, "merged", pr=pr, head_sha=sha)
        gh.comment(number, f"Merged PR #{pr} (squash). Other open PRs now need CI on their updated branches.")
        return int(pr)
    return None


def recover(cfg: Config, state: State, gh: GitHubAPI) -> None:
    """After a restart: a build that was running is re-queued, up to cfg.max_attempts, then failed."""
    for row in state.with_status("building"):
        number = row["number"]
        attempts = int(row["attempts"]) + 1
        if attempts < cfg.max_attempts:
            state.set(number, "queued", attempts=attempts, note="interrupted by a restart; will retry")
            gh.comment(number, "The factory was interrupted on this issue and will retry it.")
        else:
            state.set(
                number, "failed", attempts=attempts, note="interrupted by restarts; retry limit reached"
            )
            gh.comment(number, "The factory was interrupted on this issue again. A human should retry it.")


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

    # One dispatcher at a time: the startup cleanup below would stop another instance's containers.
    lock = (cfg.state_db.parent / "dispatcher.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another dispatcher is running; exiting", file=sys.stderr)
        return 1

    stop_leftovers()  # containers from the last process: no run survives a restart
    gh = _client(cfg)
    recover(cfg, state, gh)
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
