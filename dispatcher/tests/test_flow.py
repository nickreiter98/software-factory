"""End-to-end dispatcher flow with a real local git remote and a fake sandbox and GitHub API."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from dispatcher.config import Config
from dispatcher.dispatcher import recover, tick
from dispatcher.state import State

PATCH = """diff --git a/README.txt b/README.txt
--- a/README.txt
+++ b/README.txt
@@ -1 +1 @@
-hello
+hello world
"""

HOLD_PATCH = """diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml
--- a/.github/workflows/ci.yml
+++ b/.github/workflows/ci.yml
@@ -1 +1 @@
-old
+new
"""


class FakeGitHub:
    def __init__(self, issues: list[dict[str, Any]], origin: Path) -> None:
        self.issues = issues
        self.origin = origin
        self.comments: list[tuple[int, str]] = []
        self.prs: list[dict[str, Any]] = []
        self.checks: dict[str, list[dict[str, Any]]] = {}
        # Merge-queue fakes: heads and behind counts are set by each test; merges are recorded.
        self.heads: dict[int, str] = {}
        self.behind: dict[int, int] = {}
        self.labels: dict[int, set[str]] = {}
        self.merged: list[int] = []
        self.updated: list[int] = []

    def list_issues(self, label: str) -> list[dict[str, Any]]:
        return [i for i in self.issues if any(lbl["name"] == label for lbl in i["labels"])]

    def branch_sha(self, branch: str) -> str:
        return _git(self.origin, "rev-parse", f"refs/heads/{branch}").strip()

    def create_pr(self, head: str, base: str, title: str, body: str) -> dict[str, Any]:
        pr = {"number": 7 + len(self.prs), "head": head, "base": base, "title": title}
        self.prs.append(pr)
        return pr

    def comment(self, number: int, body: str) -> None:
        self.comments.append((number, body))

    def check_runs(self, sha: str) -> list[dict[str, Any]]:
        return self.checks.get(sha, [])

    def pull(self, number: int) -> dict[str, Any]:
        if number in self.heads:
            sha = self.heads[number]
        else:  # default: the PR head is the branch's current commit on the origin
            pr = next(p for p in self.prs if p["number"] == number)
            sha = self.branch_sha(pr["head"])
        return {"title": f"PR {number}", "head": {"sha": sha}}

    def behind_by(self, base: str, sha: str) -> int:
        number = next((n for n, s in self.heads.items() if s == sha), None)
        return self.behind.get(number, 0) if number is not None else 0

    def update_branch(self, number: int) -> None:
        self.updated.append(number)
        self.behind[number] = 0

    def merge_pr(self, number: int, sha: str, title: str) -> None:
        self.merged.append(number)

    def issue_labels(self, number: int) -> set[str]:
        return self.labels.get(number, set())


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture(autouse=True)
def git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "test")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "test@localhost")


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


def _sandbox(tmp_path: Path, patch: str) -> Path:
    """A stand-in for sandbox/run.sh: writes the given patch into the out dir."""
    script = tmp_path / "fake-sandbox.sh"
    if patch:
        script.write_text(f"#!/usr/bin/env bash\ncat > \"$4/run.patch\" <<'PATCH_EOF'\n{patch}PATCH_EOF\n")
    else:
        script.write_text('#!/usr/bin/env bash\n: > "$4/run.patch"\n')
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


def test_happy_path_opens_pr_and_marks_ci_green(tmp_path: Path, origin: Path) -> None:
    cfg = _config(tmp_path, origin, _sandbox(tmp_path, PATCH))
    gh = FakeGitHub([_issue(5)], origin)
    state = State(cfg.state_db)

    assert tick(cfg, gh, state) == "processed #5"

    row = state.get(5)
    assert row is not None and row["status"] == "pr_open" and row["pr"] == 7
    assert _git(origin, "show", "refs/heads/factory/5:README.txt") == "hello world\n"
    assert gh.prs[0]["head"] == "factory/5" and gh.prs[0]["base"] == "main"
    assert any("Opened PR #7" in body for _, body in gh.comments)

    gh.checks[row["head_sha"]] = [{"name": "ci", "status": "completed", "conclusion": "success"}]
    tick(cfg, gh, state)
    assert state.get(5)["status"] == "ci_green"  # type: ignore[index]
    assert len(gh.prs) == 1  # nothing merged, nothing reopened


def test_failed_ci_is_recorded_not_retried(tmp_path: Path, origin: Path) -> None:
    cfg = _config(tmp_path, origin, _sandbox(tmp_path, PATCH))
    gh = FakeGitHub([_issue(5)], origin)
    state = State(cfg.state_db)
    tick(cfg, gh, state)
    head = state.get(5)["head_sha"]  # type: ignore[index]
    gh.checks[head] = [{"name": "ci", "status": "completed", "conclusion": "failure"}]

    tick(cfg, gh, state)
    assert state.get(5)["status"] == "ci_failed"  # type: ignore[index]
    assert tick(cfg, gh, state) == "idle"
    assert len(gh.prs) == 1


def test_protected_paths_are_held_without_a_branch(tmp_path: Path, origin: Path) -> None:
    cfg = _config(tmp_path, origin, _sandbox(tmp_path, HOLD_PATCH))
    gh = FakeGitHub([_issue(6)], origin)
    state = State(cfg.state_db)

    tick(cfg, gh, state)

    assert state.get(6)["status"] == "hold"  # type: ignore[index]
    assert gh.prs == []
    assert "factory/6" not in _git(origin, "branch", "--list", "factory/6")


def test_empty_patch_marks_failed(tmp_path: Path, origin: Path) -> None:
    cfg = _config(tmp_path, origin, _sandbox(tmp_path, ""))
    gh = FakeGitHub([_issue(8)], origin)
    state = State(cfg.state_db)

    tick(cfg, gh, state)

    assert state.get(8)["status"] == "failed"  # type: ignore[index]
    assert gh.prs == []


def test_hold_label_is_skipped(tmp_path: Path, origin: Path) -> None:
    cfg = _config(tmp_path, origin, _sandbox(tmp_path, PATCH))
    gh = FakeGitHub([_issue(9, ("factory", "hold"))], origin)
    state = State(cfg.state_db)

    assert tick(cfg, gh, state) == "idle"
    assert state.get(9) is None


def test_pause_file_stops_everything(tmp_path: Path, origin: Path) -> None:
    cfg = _config(tmp_path, origin, _sandbox(tmp_path, PATCH))
    cfg.pause_file.write_text("")
    gh = FakeGitHub([_issue(5)], origin)
    state = State(cfg.state_db)

    assert tick(cfg, gh, state) == "paused"
    assert state.all() == []


def test_restart_requeues_then_fails_interrupted_builds(tmp_path: Path, origin: Path) -> None:
    cfg = _config(tmp_path, origin, _sandbox(tmp_path, PATCH))
    gh = FakeGitHub([], origin)
    state = State(cfg.state_db)
    state.set(3, "building")

    recover(cfg, state, gh)  # first interruption: retried
    assert state.get(3)["status"] == "queued"  # type: ignore[index]
    assert state.get(3)["attempts"] == 1  # type: ignore[index]

    state.set(3, "building", attempts=1)
    recover(cfg, state, gh)  # second interruption: the retry limit is reached
    assert state.get(3)["status"] == "failed"  # type: ignore[index]
    assert "retry limit" in (state.get(3)["note"] or "")  # type: ignore[index]
    assert any(number == 3 for number, _ in gh.comments)
