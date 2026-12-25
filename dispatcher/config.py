"""Settings. Defaults are for the real setup; tests build a Config directly."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    repo: str = "nickreiter98/black-forest-web"
    base_branch: str = "main"
    label: str = "factory"  # issues with this label are picked up
    hold_label: str = "hold"  # issues with this label are never built
    # Public clone URL (no token needed). Pushes use push_url with the token header.
    clone_url: str = "https://github.com/nickreiter98/black-forest-web.git"
    push_url: str = "https://github.com/nickreiter98/black-forest-web.git"
    token: str | None = None
    api_base: str = "https://api.github.com"
    # The sandbox script from M1: <repo-url> <commit> <task-file> <out-dir>
    sandbox_cmd: tuple[str, ...] = ("sandbox/run.sh",)
    sandbox_timeout_s: int = 2400
    poll_s: int = 60
    slots: int = 2  # sandbox runs at once
    max_attempts: int = 2  # a build interrupted by a restart is retried once, then failed
    # Usage limit: when an empty run's log matches a marker, new runs pause for usage_pause_s.
    usage_pause_s: int = 3600
    usage_limit_markers: tuple[str, ...] = ("usage limit", "rate limit", "limit reached")
    # Models per stage (README "Model choice per stage").
    spec_model: str = "claude-haiku-5-5"
    build_model: str = "claude-sonnet-5-6"
    review_model: str = "claude-sonnet-5-6"
    review_rounds: int = 2  # review rejects twice in a row -> a human decides
    # M4 merge rule 5: added plus deleted lines in one PR, above which a human merges.
    max_changed_lines: int = 400
    # M4 merge queue. Off by default: the dispatcher never merges. FACTORY_AUTO_MERGE=1 turns it on.
    auto_merge: bool = False
    state_db: Path = Path("~/.local/state/factory/state.db").expanduser()
    work_dir: Path = Path("~/.local/state/factory/work").expanduser()
    pause_file: Path = Path("~/.config/factory-paused").expanduser()
    # Changes to these paths are held for a human, never pushed as a normal PR.
    protected_paths: tuple[str, ...] = (
        ".github/",
        "sandbox/",
        "dispatcher/",
        "pyproject.toml",
        "uv.lock",
        "package.json",
        "package-lock.json",
    )
    git_name: str = "software-factory"
    git_email: str = "factory@localhost"

    @classmethod
    def from_env(cls) -> Config:
        """Production settings: the repo and token file can be overridden by environment variables."""
        repo = os.environ.get("FACTORY_REPO", cls.repo)
        token_file = Path(os.environ.get("FACTORY_TOKEN_FILE", "~/.config/factory-token")).expanduser()
        token = token_file.read_text().strip() if token_file.exists() else None
        sandbox = Path(__file__).resolve().parent.parent / "sandbox" / "run.sh"
        return cls(
            repo=repo,
            clone_url=f"https://github.com/{repo}.git",
            push_url=f"https://github.com/{repo}.git",
            token=token,
            sandbox_cmd=(str(sandbox),),
            auto_merge=os.environ.get("FACTORY_AUTO_MERGE") == "1",
        )
