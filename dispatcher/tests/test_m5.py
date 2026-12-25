"""M5: two slots, usage-limit pause, and the merge queue (off by default)."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dispatcher.config import Config
from dispatcher.dispatcher import tick
from dispatcher.state import State
from dispatcher.tests.test_flow import PATCH, FakeGitHub, _config, _issue, _sandbox, git_identity, origin

__all__ = ["git_identity", "origin"]


def _slow_sandbox(tmp_path: Path, seconds: float) -> Path:
    script = tmp_path / "slow-sandbox.sh"
    script.write_text(
        f"#!/usr/bin/env bash\nsleep {seconds}\ncat > \"$4/run.patch\" <<'PATCH_EOF'\n{PATCH}PATCH_EOF\n"
    )
    script.chmod(0o755)
    return script


def _limited_sandbox(tmp_path: Path, calls: Path) -> Path:
    """Empty patch and a usage-limit message in agent.log; counts its calls in `calls`."""
    script = tmp_path / "limited-sandbox.sh"
    script.write_text(
        f"#!/usr/bin/env bash\necho x >> '{calls}'\n"
        'echo "Error: you have hit your usage limit. Try again later." > "$4/agent.log"\n'
        ': > "$4/run.patch"\n'
    )
    script.chmod(0o755)
    return script


def test_two_slots_build_in_parallel(tmp_path: Path, origin: Path) -> None:
    cfg = _config(tmp_path, origin, _slow_sandbox(tmp_path, 1.0))
    cfg = replace(cfg, slots=2)
    gh = FakeGitHub([_issue(5), _issue(6), _issue(7)], origin)
    state = State(cfg.state_db)

    started = time.monotonic()
    first = tick(cfg, gh, state)
    elapsed = time.monotonic() - started

    assert first == "processed #5, #6"  # one batch of two, not three
    assert elapsed < 1.9  # two 1-second runs overlapped instead of taking 2 seconds
    assert state.get(7) is None
    assert tick(cfg, gh, state) == "processed #7"
    assert len(gh.prs) == 3


def test_usage_limit_waits_and_pauses_new_runs(tmp_path: Path, origin: Path) -> None:
    calls = tmp_path / "calls.txt"
    cfg = _config(tmp_path, origin, _limited_sandbox(tmp_path, calls))
    gh = FakeGitHub([_issue(5), _issue(6)], origin)
    state = State(cfg.state_db)

    tick(cfg, gh, state)
    assert state.get(5)["status"] == "waiting"  # type: ignore[index]
    assert gh.prs == []  # nothing is failed or published for a usage limit

    # The pause holds: no new runs start while it lasts.
    assert tick(cfg, gh, state) == "usage-limit pause"
    assert calls.read_text().count("x") == 2  # only the first batch ran

    # Once the pause has passed, the waiting issues are tried again.
    past = datetime.now(UTC) - timedelta(seconds=1)
    state.set_meta("paused_until", past.isoformat(timespec="seconds"))
    tick(cfg, gh, state)
    assert calls.read_text().count("x") == 4


def test_merge_queue_is_off_by_default(tmp_path: Path, origin: Path) -> None:
    cfg = _config(tmp_path, origin, _sandbox(tmp_path, PATCH))
    gh = FakeGitHub([], origin)
    gh.heads = {7: "sha7"}
    state = State(cfg.state_db)
    state.set(5, "ci_green", pr=7, head_sha="sha7")

    tick(cfg, gh, state)

    assert cfg.auto_merge is False
    assert gh.merged == []
    assert state.get(5)["status"] == "ci_green"  # type: ignore[index]


def test_merge_queue_updates_behind_branch_then_merges_one_per_tick(tmp_path: Path, origin: Path) -> None:
    cfg = replace(_config(tmp_path, origin, _sandbox(tmp_path, PATCH)), auto_merge=True)
    gh = FakeGitHub([], origin)
    gh.heads = {7: "sha7", 8: "sha8"}
    gh.behind = {7: 2, 8: 0}
    state = State(cfg.state_db)
    state.set(5, "ci_green", pr=7, head_sha="sha7")
    state.set(6, "ci_green", pr=8, head_sha="sha8")

    assert tick(cfg, gh, state) == "idle"
    assert gh.updated == [7]  # PR 7 was behind main: its branch is updated, not merged
    assert gh.merged == []
    assert state.get(5)["status"] == "pr_open"  # type: ignore[index]  # CI must run again

    assert tick(cfg, gh, state) == "merged #8"
    assert gh.merged == [8]  # one merge per tick
    assert state.get(6)["status"] == "merged"  # type: ignore[index]


def test_merge_waits_when_the_pr_head_moved(tmp_path: Path, origin: Path) -> None:
    cfg = replace(_config(tmp_path, origin, _sandbox(tmp_path, PATCH)), auto_merge=True)
    gh = FakeGitHub([], origin)
    gh.heads = {7: "new-sha"}
    state = State(cfg.state_db)
    state.set(5, "ci_green", pr=7, head_sha="old-sha")

    tick(cfg, gh, state)

    assert gh.merged == []  # the green result was for an old head: no merge until CI reruns
    row = state.get(5)
    assert row["status"] == "pr_open" and row["head_sha"] == "new-sha"  # type: ignore[index]


def test_hold_label_blocks_merge(tmp_path: Path, origin: Path) -> None:
    cfg = replace(_config(tmp_path, origin, _sandbox(tmp_path, PATCH)), auto_merge=True)
    gh = FakeGitHub([], origin)
    gh.heads = {7: "sha7"}
    gh.labels = {5: {"hold"}}
    state = State(cfg.state_db)
    state.set(5, "ci_green", pr=7, head_sha="sha7")

    tick(cfg, gh, state)

    assert gh.merged == []


def test_config_defaults_match_the_readme(tmp_path: Path) -> None:
    cfg = Config(state_db=tmp_path / "s.db", work_dir=tmp_path, pause_file=tmp_path / "p")
    assert cfg.slots == 2
    assert cfg.auto_merge is False
    assert cfg.max_attempts == 2


@pytest.mark.parametrize("marker", ["usage limit", "rate limit", "limit reached"])
def test_usage_markers_are_matched_case_insensitively(tmp_path: Path, marker: str) -> None:
    from dispatcher.build import usage_limited

    cfg = Config(work_dir=tmp_path)
    out = tmp_path / "issue-1" / "out"
    out.mkdir(parents=True)
    (out / "agent.log").write_text(f"Something about The {marker.upper()}.")
    assert usage_limited(cfg, 1) is True


def test_failed_ci_follows_a_pushed_fix(tmp_path: Path, origin: Path) -> None:
    # A new commit on the PR after a failed CI run: the old failure must not stick to the issue.
    cfg = _config(tmp_path, origin, _sandbox(tmp_path, PATCH))
    gh = FakeGitHub([], origin)
    gh.heads = {7: "fixed-sha"}
    state = State(cfg.state_db)
    state.set(5, "ci_failed", pr=7, head_sha="broken-sha")

    tick(cfg, gh, state)

    row = state.get(5)
    assert row["status"] == "pr_open" and row["head_sha"] == "fixed-sha"  # type: ignore[index]
    assert not any("CI failed" in body for _, body in gh.comments)
