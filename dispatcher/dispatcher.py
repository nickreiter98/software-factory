"""The dispatcher loop.

M3: spec check, build, and review with fix rounds. Still a human merges.
M4: merge queue that merges only when rules 1 to 8 (README "Merge safety rules") hold.
M5: two slots, usage-limit pause, restart recovery, one dispatcher at a time.
"""

from __future__ import annotations

import argparse
import fcntl
import re
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from . import agents
from .build import AgentRun, is_protected, limit_hit, publish, publish_fix, run_agent, stop_leftovers
from .config import Config
from .github import GitHubAPI
from .state import State

TASK_TEMPLATE = """Task from GitHub issue #{number}: {title}

{body}
{context}
Rules:
- Make only the change this issue describes.
- Add or update tests for it.
- Do not change CI files, dependency files, or anything under sandbox/ or dispatcher/.
- When done, reply with one line saying what you changed.
"""

FIX_SUFFIX = """
A reviewer rejected the previous attempt. Fix these reasons on top of the current code, and change
nothing else:
{feedback}
"""

# Statuses that mean "a PR exists and its head is in head_sha": a new head resets the review.
PR_STATUSES = ("reviewing", "pr_open", "ci_green", "ci_failed")


@dataclass
class Job:
    kind: str  # spec | build | fix | review
    number: int
    title: str
    body: str
    prior: str  # the status to go back to if the job cannot finish (usage limit)
    comments: str = ""  # human comments on the issue
    base_sha: str = ""  # build and spec: main's head
    branch: str = ""  # fix: the PR branch
    head_sha: str = ""  # fix and review: the PR head
    round: int = 1
    feedback: str = ""  # fix: the reviewer's reasons
    diff: str = ""  # review: the PR diff


@dataclass
class Result:
    job: Job
    run: AgentRun | None = None
    head_sha: str = ""  # build and fix: the head after publishing, if a patch was published


def tick(cfg: Config, gh: GitHubAPI, state: State) -> str:
    if cfg.pause_file.exists():
        return "paused"
    _sync_questions(gh, state)
    _update_ci(cfg, gh, state)
    merged = _merge_next(cfg, gh, state)
    if _usage_paused(state):
        return "usage-limit pause"
    jobs = _next_jobs(cfg, gh, state)
    if jobs:
        _run(cfg, gh, state, jobs)
        return "ran " + ", ".join(f"{j.kind} #{j.number}" for j in jobs)
    return f"merged #{merged}" if merged else "idle"


# --- picking work -----------------------------------------------------------------------------------


def _labels(issue: dict[str, Any]) -> set[str]:
    return {label["name"] for label in issue.get("labels", [])}


def _next_jobs(cfg: Config, gh: GitHubAPI, state: State) -> list[Job]:
    open_issues = {i["number"]: i for i in gh.list_issues(cfg.label)}
    for number, issue in open_issues.items():
        if state.get(number) is None and cfg.hold_label not in _labels(issue):
            state.set(number, "queued")
    jobs: list[Job] = []
    for status, kind in (("reviewing", "review"), ("ready", "build"), ("fixing", "fix"), ("queued", "spec")):
        for row in state.with_status(status):
            if len(jobs) >= cfg.slots:
                return jobs
            number = row["number"]
            open_issue = open_issues.get(number)
            if open_issue is None or cfg.hold_label in _labels(open_issue):
                continue
            attempts = int(row["attempts"]) + 1
            if attempts > cfg.max_attempts:
                _say(
                    gh,
                    number,
                    "The factory was interrupted on this issue too often. A human should look at it.",
                )
                state.set(number, "failed", note="retry limit reached")
                continue
            state.set(number, row["status"], attempts=attempts)  # count this start
            try:
                jobs.append(_make_job(cfg, gh, kind, row, open_issue))
            except Exception as exc:  # noqa: BLE001
                _fail(gh, state, number, exc)
    return jobs


def _make_job(cfg: Config, gh: GitHubAPI, kind: str, row: dict[str, Any], issue: dict[str, Any]) -> Job:
    number, title, body, prior = row["number"], issue["title"], issue.get("body") or "", row["status"]
    extra = row["extra"]
    comments = agents.conversation(gh.issue_comments(number))
    if kind == "spec":
        return Job(
            "spec", number, title, body, prior, comments=comments, base_sha=gh.branch_sha(cfg.base_branch)
        )
    if kind == "build":
        return Job(
            "build", number, title, body, prior, comments=comments, base_sha=gh.branch_sha(cfg.base_branch)
        )
    if kind == "fix":
        return Job(
            "fix",
            number,
            title,
            body,
            prior,
            comments=comments,
            branch=row["branch"],
            head_sha=row["head_sha"],
            round=int(extra.get("round", 2)),
            feedback=str(extra.get("feedback", "")),
        )
    files = gh.pull_files(row["pr"])
    return Job(
        "review",
        number,
        title,
        body,
        prior,
        head_sha=row["head_sha"],
        round=int(extra.get("round", 1)),
        diff=agents.diff_text(files),
    )


# --- running jobs -----------------------------------------------------------------------------------


def _run(cfg: Config, gh: GitHubAPI, state: State, jobs: list[Job]) -> None:
    with ThreadPoolExecutor(max_workers=cfg.slots) as pool:
        futures = {pool.submit(_work, cfg, job): job for job in jobs}
        for future in as_completed(futures):
            job = futures[future]
            try:
                result = future.result()
                _finish(cfg, gh, state, result)
            except Exception as exc:  # noqa: BLE001 - any failure is recorded, not retried silently
                _fail(gh, state, job.number, exc)


def _work(cfg: Config, job: Job) -> Result:
    """Runs in a worker thread: the sandbox and the git push. No state, no GitHub API."""
    n = job.number
    if job.kind == "spec":
        prompt = agents.spec_prompt(n, job.title, job.body, job.comments)
        return Result(job, run=run_agent(cfg, n, "spec", job.base_sha, prompt, cfg.spec_model))
    if job.kind == "review":
        prompt = agents.review_prompt(n, job.title, job.body, job.diff)
        return Result(job, run=run_agent(cfg, n, "review", job.head_sha, prompt, cfg.review_model))

    context = f"\nConversation on the issue:\n{job.comments}\n" if job.comments else ""
    task = TASK_TEMPLATE.format(number=n, title=job.title, body=job.body, context=context)
    if job.kind == "fix":
        task += FIX_SUFFIX.format(feedback=job.feedback)
        run = run_agent(cfg, n, "fix", job.head_sha, task, cfg.build_model)
    else:
        run = run_agent(cfg, n, "build", job.base_sha, task, cfg.build_model)
    if not run.patch.strip() or run.held_paths:
        return Result(job, run=run)
    if job.kind == "fix":
        head = publish_fix(cfg, n, job.branch, job.head_sha, run.patch, job.round)
    else:
        head = publish(cfg, n, f"factory/{n}", job.base_sha, run.patch, job.title)
    return Result(job, run=run, head_sha=head)


def _finish(cfg: Config, gh: GitHubAPI, state: State, result: Result) -> None:
    job, run, n = result.job, result.run, result.job.number
    if run is not None and not run.patch.strip() and limit_hit(cfg, run.log):
        # The issue is not at fault: go back to where it was and pause new runs.
        attempts = int((state.get(n) or {}).get("attempts", 1))
        state.set(n, job.prior, attempts=max(0, attempts - 1))
        _pause_new_runs(cfg, state)
        return
    if job.kind == "spec":
        _finish_spec(cfg, gh, state, job, run)
    elif job.kind == "review":
        _finish_review(cfg, gh, state, job, run)
    else:
        _finish_build(cfg, gh, state, result)


def _finish_spec(cfg: Config, gh: GitHubAPI, state: State, job: Job, run: AgentRun | None) -> None:
    ready, question = agents.parse_spec(run.log if run else "")
    if ready:
        state.set(job.number, "ready", attempts=0, extra={"round": 1})
        return
    comment_id = _say(gh, job.number, f"Before I build this, one question: {question}")
    state.set(job.number, "question", attempts=0, extra={"asked_after": comment_id})


def _finish_build(cfg: Config, gh: GitHubAPI, state: State, result: Result) -> None:
    job, run, n = result.job, result.run, result.job.number
    if run is not None and run.held_paths:
        paths = ", ".join(f"`{p}`" for p in run.held_paths)
        state.set(n, "hold", note=f"protected paths: {paths}")
        _say(gh, n, f"Held for human review: the change touches protected paths {paths}.")
        return
    if not result.head_sha:
        state.set(n, "failed", note="agent made no change")
        _say(gh, n, "The factory built nothing for this issue. A human should look at it.")
        return
    if job.kind == "fix":
        state.set(n, "reviewing", head_sha=result.head_sha, attempts=0, extra={"round": job.round})
        _say(gh, n, f"Pushed fix round {job.round}. Review is running.")
        return
    body = f"Refs #{n}. Built by the factory; review and CI decide, a human merges."
    pr = gh.create_pr(f"factory/{n}", cfg.base_branch, job.title, body)
    state.set(
        n,
        "reviewing",
        branch=f"factory/{n}",
        pr=pr["number"],
        head_sha=result.head_sha,
        attempts=0,
        extra={"round": 1, "approved_head": ""},
    )
    _say(gh, n, f"Opened PR #{pr['number']}. Review is running.")


def _finish_review(cfg: Config, gh: GitHubAPI, state: State, job: Job, run: AgentRun | None) -> None:
    n = job.number
    approved, notes = agents.parse_verdict(run.log if run else "")
    if approved:
        state.set(n, "pr_open", attempts=0, extra={"approved_head": job.head_sha})
        _say(gh, n, "Review approved this commit. CI is running.")
        return
    if job.round < cfg.review_rounds:
        state.set(n, "fixing", attempts=0, extra={"round": job.round + 1, "feedback": notes})
        _say(gh, n, f"Review round {job.round} rejected this commit. Fixing:\n{notes}")
        return
    state.set(n, "review_failed", attempts=0, extra={"feedback": notes})
    _say(gh, n, f"Review rejected the change {job.round} times. A human decides what happens next:\n{notes}")


# --- CI, questions and the merge queue --------------------------------------------------------------


def _sync_questions(gh: GitHubAPI, state: State) -> None:
    """A human answer to a spec question puts the issue back in the spec check."""
    for row in state.with_status("question"):
        asked = int(row["extra"].get("asked_after", 0))
        if any(agents.is_human(c) and int(c["id"]) > asked for c in gh.issue_comments(row["number"])):
            state.set(row["number"], "queued", attempts=0, extra={"asked_after": 0})


def _update_ci(cfg: Config, gh: GitHubAPI, state: State) -> None:
    for row in [r for status in PR_STATUSES for r in state.with_status(status)]:
        n, pr = row["number"], row["pr"]
        live_head = gh.pull(pr)["head"]["sha"]
        if live_head != row["head_sha"]:
            # A commit landed on the PR (a human push, or the branch update from main): review it again.
            state.set(n, "reviewing", head_sha=live_head, attempts=0, extra={"round": 1, "approved_head": ""})
            if row["status"] != "reviewing":
                _say(gh, n, "A new commit is on the PR. Review runs again on it.")
            continue
        if row["status"] != "pr_open":
            continue
        runs = [r for r in gh.check_runs(row["head_sha"]) if r["name"] == "ci"]
        if not runs or runs[0]["status"] != "completed":
            continue
        if runs[0]["conclusion"] == "success":
            state.set(n, "ci_green", pr=pr, head_sha=row["head_sha"])
            tail = "The merge queue merges it if every rule holds; otherwise a human merges."
            _say(
                gh,
                n,
                f"PR #{pr}: CI passed. {tail}" if cfg.auto_merge else f"PR #{pr}: CI passed. A human merges.",
            )
        else:
            state.set(n, "ci_failed", pr=pr, head_sha=row["head_sha"])
            _say(gh, n, f"PR #{pr}: CI failed. A human decides what happens next.")


TEST_DEF = re.compile(r"\bdef test_")
SKIP_MARK = re.compile(r"pytest\.mark\.skip|pytest\.skip|\bxfail\b|\.skip\(|\bit\.skip\b|\bdescribe\.skip\b")


def rule_violation(cfg: Config, files: list[dict[str, Any]]) -> str | None:
    """M4 rules 3, 4, 5 and 6 on a PR's changed files. Returns the first violated rule, or None."""
    protected = sorted(f["filename"] for f in files if is_protected(f["filename"], cfg))
    if protected:
        # Rule 3 (and rule 4: dependency files are protected).
        return "rule 3: changes protected paths (" + ", ".join(protected) + ")"
    changed = sum(int(f.get("additions", 0)) + int(f.get("deletions", 0)) for f in files)
    if changed > cfg.max_changed_lines:
        return f"rule 5: the diff changes {changed} lines (limit {cfg.max_changed_lines})"
    removed = added = 0
    skipped = False
    for f in files:
        patch = f.get("patch")
        if patch is None:
            if f.get("changes", 0):
                return f"rule 6: the diff of {f['filename']} cannot be read"
            continue
        for line in str(patch).splitlines():
            if line.startswith("-") and not line.startswith("---") and TEST_DEF.search(line):
                removed += 1
            elif line.startswith("+") and not line.startswith("+++"):
                if TEST_DEF.search(line):
                    added += 1
                if SKIP_MARK.search(line):
                    skipped = True
    if removed > added:
        return f"rule 6: {removed - added} test(s) removed"
    if skipped:
        return "rule 6: a test is newly skipped"
    return None


def _merge_next(cfg: Config, gh: GitHubAPI, state: State) -> int | None:
    """Merge at most one PR per tick, and only when rules 1 to 8 hold. Off unless cfg.auto_merge is set."""
    if not cfg.auto_merge:
        return None
    for row in sorted(state.with_status("ci_green"), key=lambda r: r["pr"]):
        n, pr, sha = row["number"], row["pr"], row["head_sha"]
        if cfg.hold_label in gh.issue_labels(n):  # rule 7
            continue
        if row["extra"].get("approved_head") != sha:  # rule 2: this exact head was approved
            continue
        live = gh.pull(pr)
        if live["head"]["sha"] != sha:
            continue  # the next tick sees the new head and reviews it
        violation = rule_violation(cfg, gh.pull_files(pr))
        if violation:
            state.set(n, "hold", note=f"merge blocked: {violation}")
            _say(gh, n, f"Not merged by the factory: {violation}. A human merges.")
            continue
        if gh.behind_by(cfg.base_branch, sha) > 0:  # rule 1: strict, up to date with main
            gh.update_branch(pr)
            state.set(n, "ci_green", pr=pr, head_sha=sha, note="branch updated from main; CI runs again")
            return None
        gh.merge_pr(pr, sha, live["title"])
        state.set(n, "merged", pr=pr, head_sha=sha)
        _say(gh, n, f"Merged PR #{pr} (squash). Other open PRs now need CI on their updated branches.")
        return int(pr)
    return None


# --- helpers ----------------------------------------------------------------------------------------


def _say(gh: GitHubAPI, number: int, text: str) -> int:
    return gh.comment(number, agents.FACTORY_PREFIX + text)


def _fail(gh: GitHubAPI, state: State, number: int, exc: BaseException) -> None:
    state.set(number, "failed", note=f"{type(exc).__name__}: {exc}")
    _say(gh, number, "The factory failed on this issue. See the dispatcher log.")
    traceback.print_exception(exc)


def _pause_new_runs(cfg: Config, state: State) -> None:
    until = datetime.now(UTC).timestamp() + cfg.usage_pause_s
    state.set_meta("paused_until", datetime.fromtimestamp(until, UTC).isoformat(timespec="seconds"))


def _usage_paused(state: State) -> bool:
    value = state.get_meta("paused_until")
    return value is not None and datetime.fromisoformat(value) > datetime.now(UTC)


def recover(cfg: Config, state: State, gh: GitHubAPI) -> None:
    """After a restart: in-flight statuses are kept, so their job runs again.

    Attempts count the starts. Rows from M2 and M5 used statuses that no longer exist; map them.
    """
    for row in state.with_status("building"):
        state.set(row["number"], "queued", attempts=0)
    for row in state.with_status("waiting"):
        state.set(row["number"], "queued", attempts=0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dispatcher")
    parser.add_argument("command", choices=["run", "once", "status"])
    args = parser.parse_args(argv)

    cfg = Config.from_env()
    state = State(cfg.state_db)
    if args.command == "status":
        for row in state.all():
            print(row["number"], row["status"], row["pr"] or "-", row["attempts"], row["note"] or "")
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
