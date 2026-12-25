"""End-to-end dispatcher flow (M3 and M4): a real local git remote, a fake sandbox and a fake GitHub API.

The fake sandbox answers by stage: spec checks and reviews are read from the task text, and the
answer is chosen by environment variables so each test can pick the outcome.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from dispatcher.agents import FACTORY_PREFIX, parse_spec, parse_verdict
from dispatcher.config import Config
from dispatcher.dispatcher import recover, rule_violation, tick
from dispatcher.state import State

PATCH = """diff --git a/README.txt b/README.txt
--- a/README.txt
+++ b/README.txt
@@ -1 +1 @@
-hello
+hello world
"""

FIX_PATCH = """diff --git a/README.txt b/README.txt
--- a/README.txt
+++ b/README.txt
@@ -1 +1 @@
-hello world
+hello world!
"""

HOLD_PATCH = """diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml
--- a/.github/workflows/ci.yml
+++ b/.github/workflows/ci.yml
@@ -1 +1 @@
-old
+new
"""

FAKE_SANDBOX = r"""#!/usr/bin/env bash
# Stand-in for sandbox/run.sh. $3 is the task file, $4 the out dir.
echo "$MODEL $(head -c 40 "$3" | tr '\n' ' ')" >> "$FAKE_LOG"
[ -n "${FAKE_SLEEP:-}" ] && sleep "$FAKE_SLEEP"
if grep -q '^SPEC CHECK' "$3"; then
  if [ "${FAKE_SPEC:-ready}" = question ]; then echo "QUESTION: which file?" > "$4/agent.log"
  else echo READY > "$4/agent.log"; fi
  exit 0
fi
if grep -q '^REVIEW' "$3"; then
  if [ "${FAKE_REVIEW:-approve}" = reject ]; then printf 'Missing a test.\nVERDICT: REJECT\n' > "$4/agent.log"
  else echo "VERDICT: APPROVE" > "$4/agent.log"; fi
  exit 0
fi
if [ -n "${FAKE_LIMIT:-}" ]; then echo "usage limit reached" > "$4/agent.log"; : > "$4/run.patch"; exit 0; fi
echo "done" > "$4/agent.log"
if [ -n "${FAKE_EMPTY:-}" ]; then : > "$4/run.patch"; exit 0; fi
if [ -n "${FAKE_HOLD:-}" ]; then cat > "$4/run.patch" <<'PATCH_EOF'
__HOLD__PATCH_EOF
exit 0; fi
if grep -q 'reviewer rejected' "$3"; then cat > "$4/run.patch" <<'PATCH_EOF'
__FIX__PATCH_EOF
else cat > "$4/run.patch" <<'PATCH_EOF'
__PATCH__PATCH_EOF
fi
"""


class FakeGitHub:
    def __init__(self, issues: list[dict[str, Any]], origin: Path) -> None:
        self.issues = issues
        self.issue_map = {i["number"]: i for i in issues}
        self.origin = origin
        self.comments: list[tuple[int, str]] = []
        self.thread: dict[int, list[dict[str, Any]]] = {}
        self._next_id = 100
        self.prs: list[dict[str, Any]] = []
        self.checks: dict[str, list[dict[str, Any]]] = {}
        self.heads: dict[int, str] = {}  # overrides the PR head, as if someone pushed to it
        self.behind: dict[int, int] = {}
        self.labels: dict[int, set[str]] = {}
        self.merged: list[int] = []
        self.updated: list[int] = []

    def list_issues(self, label: str) -> list[dict[str, Any]]:
        return [i for i in self.issues if any(lbl["name"] == label for lbl in i["labels"])]

    def issue(self, number: int) -> dict[str, Any]:
        return self.issue_map[number]

    def issue_labels(self, number: int) -> set[str]:
        return {lbl["name"] for lbl in self.issue_map[number]["labels"]} | self.labels.get(number, set())

    def branch_sha(self, branch: str) -> str:
        return _git(self.origin, "rev-parse", f"refs/heads/{branch}").strip()

    def create_pr(self, head: str, base: str, title: str, body: str) -> dict[str, Any]:
        pr = {"number": 7 + len(self.prs), "head": head, "base": base, "title": title}
        self.prs.append(pr)
        return pr

    def _pr(self, number: int) -> dict[str, Any]:
        return next(p for p in self.prs if p["number"] == number)

    def pull(self, number: int) -> dict[str, Any]:
        sha = self.heads[number] if number in self.heads else self.branch_sha(self._pr(number)["head"])
        return {"title": f"PR {number}", "head": {"sha": sha}}

    def pull_files(self, number: int) -> list[dict[str, Any]]:
        branch = self._pr(number)["head"]
        names = _git(self.origin, "diff", "--name-only", "refs/heads/main", f"refs/heads/{branch}").split()
        files = []
        for name in names:
            patch = _git(self.origin, "diff", "refs/heads/main", f"refs/heads/{branch}", "--", name)
            added = sum(1 for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
            removed = sum(1 for ln in patch.splitlines() if ln.startswith("-") and not ln.startswith("---"))
            files.append(
                {
                    "filename": name,
                    "additions": added,
                    "deletions": removed,
                    "changes": added + removed,
                    "patch": patch,
                }
            )
        return files

    def behind_by(self, base: str, sha: str) -> int:
        number = next((p["number"] for p in self.prs if self.pull(p["number"])["head"]["sha"] == sha), None)
        return self.behind.get(number, 0) if number is not None else 0

    def update_branch(self, number: int) -> None:
        self.updated.append(number)
        self.behind[number] = 0

    def merge_pr(self, number: int, sha: str, title: str) -> None:
        self.merged.append(number)

    def comment(self, number: int, body: str) -> int:
        self._next_id += 1
        self.comments.append((number, body))
        self.thread.setdefault(number, []).append({"id": self._next_id, "body": body})
        return self._next_id

    def add_human_comment(self, number: int, body: str) -> int:
        self._next_id += 1
        self.thread.setdefault(number, []).append({"id": self._next_id, "body": body})
        return self._next_id

    def issue_comments(self, number: int) -> list[dict[str, Any]]:
        return list(self.thread.get(number, []))

    def check_runs(self, sha: str) -> list[dict[str, Any]]:
        return self.checks.get(sha, [])

    def factory_says(self, number: int) -> list[str]:
        return [body for n, body in self.comments if n == number]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture(autouse=True)
def git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "test")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "test@localhost")


@pytest.fixture(autouse=True)
def fake_agent_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    log = tmp_path / "agent-calls.txt"
    monkeypatch.setenv("FAKE_LOG", str(log))
    for var in ("FAKE_SPEC", "FAKE_REVIEW", "FAKE_LIMIT", "FAKE_EMPTY", "FAKE_HOLD", "FAKE_SLEEP"):
        monkeypatch.delenv(var, raising=False)
    return log


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "README.txt").write_text("hello\n")
    _git(seed, "add", "README.txt")
    _git(seed, "commit", "-q", "-m", "initial")
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(bare)], check=True)
    return bare


@pytest.fixture
def sandbox(tmp_path: Path) -> Path:
    script = tmp_path / "fake-sandbox.sh"
    text = (
        FAKE_SANDBOX.replace("__PATCH__", PATCH).replace("__FIX__", FIX_PATCH).replace("__HOLD__", HOLD_PATCH)
    )
    script.write_text(text)
    script.chmod(0o755)
    return script


def _config(tmp_path: Path, origin: Path, sandbox: Path) -> Config:
    return Config(
        repo="test/repo",
        clone_url=str(origin),
        push_url=str(origin),
        token=None,
        sandbox_cmd=(str(sandbox),),
        state_db=tmp_path / "state.db",
        work_dir=tmp_path / "work",
        pause_file=tmp_path / "paused",
        poll_s=0,
    )


def _issue(number: int, labels: tuple[str, ...] = ("factory",)) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"Change line {number}",
        "body": "Replace hello with hello world.",
        "labels": [{"name": name} for name in labels],
    }


def _setup(
    tmp_path: Path, origin: Path, sandbox: Path, issues: list[dict[str, Any]], **overrides: Any
) -> tuple[Config, FakeGitHub, State]:
    cfg = replace(_config(tmp_path, origin, sandbox), **overrides)
    return cfg, FakeGitHub(issues, origin), State(cfg.state_db)


def _row(state: State, number: int) -> dict[str, Any]:
    row = state.get(number)
    assert row is not None, f"no state for issue {number}"
    return row


def _ticks(cfg: Config, gh: FakeGitHub, state: State, count: int) -> list[str]:
    return [tick(cfg, gh, state) for _ in range(count)]


def _green(gh: FakeGitHub, state: State, number: int) -> None:
    head = _row(state, number)["head_sha"]
    gh.checks[head] = [{"name": "ci", "status": "completed", "conclusion": "success"}]


def _to_pr_open(cfg: Config, gh: FakeGitHub, state: State, number: int) -> None:
    """Spec ready, built, review approved: the PR is pr_open with CI pending."""
    _ticks(cfg, gh, state, 3)
    assert _row(state, number)["status"] == "pr_open"


# --- M3: spec check, build, review ------------------------------------------------------------------


def test_full_path_to_ci_green_without_merging(tmp_path: Path, origin: Path, sandbox: Path) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)])

    _to_pr_open(cfg, gh, state, 5)
    row = _row(state, 5)
    assert row["pr"] == 7 and row["extra"]["approved_head"] == row["head_sha"]
    assert _git(origin, "show", "refs/heads/factory/5:README.txt") == "hello world\n"

    _green(gh, state, 5)
    tick(cfg, gh, state)
    assert _row(state, 5)["status"] == "ci_green"
    assert gh.merged == []  # auto-merge is off by default
    assert any("Review approved" in b for b in gh.factory_says(5))


def test_spec_question_waits_for_a_human_answer(
    tmp_path: Path, origin: Path, sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)])
    monkeypatch.setenv("FAKE_SPEC", "question")

    tick(cfg, gh, state)
    row = _row(state, 5)
    assert row["status"] == "question"
    assert any(b.startswith(FACTORY_PREFIX) and "one question" in b for b in gh.factory_says(5))
    assert tick(cfg, gh, state) == "idle"  # nothing runs until someone answers

    monkeypatch.setenv("FAKE_SPEC", "ready")
    gh.add_human_comment(5, "It is README.txt, the first line.")
    tick(cfg, gh, state)
    assert _row(state, 5)["status"] == "ready"


def test_rejected_twice_goes_to_a_human(
    tmp_path: Path, origin: Path, sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)])
    monkeypatch.setenv("FAKE_REVIEW", "reject")

    _ticks(cfg, gh, state, 4)  # spec, build, review round 1, fix build
    assert _row(state, 5)["status"] == "reviewing"  # round 2 review pending
    tick(cfg, gh, state)  # review round 2 rejects
    assert _row(state, 5)["status"] == "review_failed"
    assert gh.merged == []


def test_one_rejection_is_fixed_then_approved(
    tmp_path: Path, origin: Path, sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)])
    monkeypatch.setenv("FAKE_REVIEW", "reject")
    _ticks(cfg, gh, state, 3)  # spec, build, review round 1 rejects
    assert _row(state, 5)["status"] == "fixing"

    monkeypatch.setenv("FAKE_REVIEW", "approve")
    _ticks(cfg, gh, state, 2)  # fix build, then review round 2 approves
    row = _row(state, 5)
    assert row["status"] == "pr_open" and row["head_sha"] == row["extra"]["approved_head"]
    assert _git(origin, "show", "refs/heads/factory/5:README.txt") == "hello world!\n"


def test_hold_label_skips_the_issue(tmp_path: Path, origin: Path, sandbox: Path) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(9, ("factory", "hold"))])
    assert tick(cfg, gh, state) == "idle"
    assert state.get(9) is None


def test_pause_file_stops_everything(tmp_path: Path, origin: Path, sandbox: Path) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)])
    cfg.pause_file.write_text("")
    assert tick(cfg, gh, state) == "paused"
    assert state.all() == []


def test_failed_ci_is_recorded_not_retried(tmp_path: Path, origin: Path, sandbox: Path) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)])
    _to_pr_open(cfg, gh, state, 5)
    gh.checks[_row(state, 5)["head_sha"]] = [{"name": "ci", "status": "completed", "conclusion": "failure"}]

    tick(cfg, gh, state)
    assert _row(state, 5)["status"] == "ci_failed"
    assert len(gh.prs) == 1


def test_a_pushed_fix_restarts_review(tmp_path: Path, origin: Path, sandbox: Path) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)])
    _to_pr_open(cfg, gh, state, 5)
    gh.heads[7] = "pushed-by-a-human"

    tick(cfg, gh, state)  # the new head is reviewed in this tick
    row = _row(state, 5)
    assert row["head_sha"] == "pushed-by-a-human"
    assert row["extra"]["approved_head"] == "pushed-by-a-human"
    assert any("new commit" in b for b in gh.factory_says(5))


def test_restart_requeues_legacy_building_rows_and_counts_retries(
    tmp_path: Path, origin: Path, sandbox: Path
) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [])
    state.set(3, "building")
    recover(cfg, state, gh)
    assert _row(state, 3)["status"] == "queued"


def test_retry_limit_fails_a_job_that_keeps_getting_interrupted(
    tmp_path: Path, origin: Path, sandbox: Path
) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)])
    state.set(5, "ready", attempts=cfg.max_attempts, extra={"round": 1})
    tick(cfg, gh, state)
    assert _row(state, 5)["status"] == "failed"
    assert any("interrupted" in b for b in gh.factory_says(5))


def test_two_slots_run_in_parallel(
    tmp_path: Path, origin: Path, sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5), _issue(6), _issue(7)], slots=2)
    monkeypatch.setenv("FAKE_SLEEP", "1")

    started = time.monotonic()
    assert tick(cfg, gh, state) == "ran spec #5, spec #6"  # two spec checks overlap
    assert time.monotonic() - started < 1.9
    assert _row(state, 7)["status"] == "queued"  # waits for a free slot


def test_usage_limit_keeps_the_stage_and_pauses_new_runs(
    tmp_path: Path, origin: Path, sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)])
    tick(cfg, gh, state)  # spec ready
    monkeypatch.setenv("FAKE_LIMIT", "1")
    tick(cfg, gh, state)  # build hits the limit
    assert _row(state, 5)["status"] == "ready"  # same stage, to be retried
    assert _row(state, 5)["attempts"] == 0  # the limit does not count as an attempt

    assert tick(cfg, gh, state) == "usage-limit pause"
    monkeypatch.delenv("FAKE_LIMIT")
    state.set_meta("paused_until", (datetime.now(UTC) - timedelta(seconds=1)).isoformat(timespec="seconds"))
    tick(cfg, gh, state)
    assert _row(state, 5)["status"] == "reviewing"


# --- M4: merge queue and rules ----------------------------------------------------------------------


def test_merge_queue_merges_an_approved_green_pr(tmp_path: Path, origin: Path, sandbox: Path) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)], auto_merge=True)
    _to_pr_open(cfg, gh, state, 5)
    _green(gh, state, 5)

    assert tick(cfg, gh, state) == "merged #7"  # CI green is recorded, the rules pass, it merges
    assert gh.merged == [7]
    assert _row(state, 5)["status"] == "merged"


def test_unapproved_green_pr_is_not_merged(tmp_path: Path, origin: Path, sandbox: Path) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)], auto_merge=True)
    gh.heads[7] = "abc"
    state.set(5, "ci_green", pr=7, head_sha="abc", extra={"approved_head": ""})
    tick(cfg, gh, state)
    assert gh.merged == []


def test_behind_branch_is_updated_before_it_can_merge(tmp_path: Path, origin: Path, sandbox: Path) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)], auto_merge=True)
    _to_pr_open(cfg, gh, state, 5)
    _green(gh, state, 5)
    gh.behind[7] = 2

    tick(cfg, gh, state)
    assert gh.updated == [7] and gh.merged == []


def test_hold_label_blocks_the_merge(tmp_path: Path, origin: Path, sandbox: Path) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)], auto_merge=True)
    _to_pr_open(cfg, gh, state, 5)
    _green(gh, state, 5)
    gh.labels[5] = {"hold"}
    tick(cfg, gh, state)
    tick(cfg, gh, state)
    assert gh.merged == []


def test_pause_file_blocks_the_merge(tmp_path: Path, origin: Path, sandbox: Path) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)], auto_merge=True)
    _to_pr_open(cfg, gh, state, 5)
    _green(gh, state, 5)
    cfg.pause_file.write_text("")
    tick(cfg, gh, state)
    assert gh.merged == []


def test_protected_path_blocks_auto_merge(tmp_path: Path, origin: Path, sandbox: Path) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(5)], auto_merge=True)
    _to_pr_open(cfg, gh, state, 5)
    _green(gh, state, 5)
    files = [{"filename": "pyproject.toml", "additions": 1, "deletions": 0, "changes": 1, "patch": "+x"}]
    assert rule_violation(cfg, files) is not None
    gh.pull_files = lambda number: files  # type: ignore[method-assign]
    tick(cfg, gh, state)
    assert gh.merged == [] and _row(state, 5)["status"] == "hold"


def test_large_diff_blocks_auto_merge(tmp_path: Path, origin: Path, sandbox: Path) -> None:
    cfg = replace(_config(tmp_path, origin, sandbox), max_changed_lines=1)
    files = [{"filename": "a.html", "additions": 5, "deletions": 0, "changes": 5, "patch": "+x"}]
    assert rule_violation(cfg, files) == "rule 5: the diff changes 5 lines (limit 1)"


def test_removed_or_skipped_tests_block_auto_merge(tmp_path: Path, origin: Path, sandbox: Path) -> None:
    cfg = _config(tmp_path, origin, sandbox)
    removed = [
        {
            "filename": "tests/t.py",
            "additions": 0,
            "deletions": 1,
            "changes": 1,
            "patch": "-def test_one():\n-    pass\n",
        }
    ]
    assert rule_violation(cfg, removed) == "rule 6: 1 test(s) removed"
    skipped = [
        {
            "filename": "tests/t.py",
            "additions": 1,
            "deletions": 0,
            "changes": 1,
            "patch": "+@pytest.mark.skip\n",
        }
    ]
    assert rule_violation(cfg, skipped) == "rule 6: a test is newly skipped"
    renamed = [
        {
            "filename": "tests/t.py",
            "additions": 1,
            "deletions": 1,
            "changes": 2,
            "patch": "-def test_one():\n+def test_two():\n",
        }
    ]
    assert rule_violation(cfg, renamed) is None


# --- parsing the agents' answers -------------------------------------------------------------------


def test_spec_answers_are_read_from_the_last_line() -> None:
    assert parse_spec("I looked at it.\nREADY\n") == (True, "")
    ready, question = parse_spec("Hmm.\nQUESTION: Which page?\n")
    assert not ready and question == "Which page?"
    ready, question = parse_spec("no idea what to say")
    assert not ready and question  # an unclear answer asks a question


def test_verdicts_are_read_and_unclear_ones_reject() -> None:
    assert parse_verdict("looks fine\nVERDICT: APPROVE") == (True, "looks fine")
    approved, notes = parse_verdict("Missing a test.\nVERDICT: REJECT")
    assert not approved and notes == "Missing a test."
    approved, notes = parse_verdict("VERDICT: REJECT")
    assert not approved and notes
    approved, notes = parse_verdict("no verdict here")
    assert not approved


def test_empty_build_fails(
    tmp_path: Path, origin: Path, sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(8)])
    monkeypatch.setenv("FAKE_EMPTY", "1")
    _ticks(cfg, gh, state, 2)  # spec, then the build that changes nothing
    assert _row(state, 8)["status"] == "failed"
    assert gh.prs == []


def test_protected_paths_are_held(
    tmp_path: Path, origin: Path, sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, gh, state = _setup(tmp_path, origin, sandbox, [_issue(9)])
    monkeypatch.setenv("FAKE_HOLD", "1")
    _ticks(cfg, gh, state, 2)
    assert _row(state, 9)["status"] == "hold"
    assert gh.prs == []
