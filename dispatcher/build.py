"""Build one issue: run the sandbox, check the patch, publish a branch."""

from __future__ import annotations

import base64
import re
import shutil
import subprocess
from dataclasses import dataclass

from .config import Config


@dataclass
class Built:
    patch: str  # empty if the agent made no change
    held_paths: list[str]  # protected paths the patch touches


def changed_paths(patch: str) -> list[str]:
    return re.findall(r"^diff --git a/(\S+) b/", patch, flags=re.MULTILINE)


def is_protected(path: str, cfg: Config) -> bool:
    return any(path == p or path.startswith(p) for p in cfg.protected_paths)


def run_sandbox(cfg: Config, number: int, base_sha: str, task_text: str) -> Built:
    out = cfg.work_dir / f"issue-{number}" / "out"
    shutil.rmtree(out.parent, ignore_errors=True)
    out.mkdir(parents=True)
    task = out.parent / "task.md"
    task.write_text(task_text)
    subprocess.run(
        [*cfg.sandbox_cmd, cfg.clone_url, base_sha, str(task), str(out)],
        check=False,
        timeout=cfg.sandbox_timeout_s,
    )
    patch_file = out / "run.patch"
    patch = patch_file.read_text() if patch_file.exists() else ""
    held = [p for p in changed_paths(patch) if is_protected(p, cfg)]
    return Built(patch=patch, held_paths=held)


def usage_limited(cfg: Config, number: int) -> bool:
    """True if the agent's log for this issue shows it hit its usage limit."""
    log = cfg.work_dir / f"issue-{number}" / "out" / "agent.log"
    if not log.exists():
        return False
    text = log.read_text(errors="replace").lower()
    return any(marker in text for marker in cfg.usage_limit_markers)


def stop_leftovers() -> None:
    """Stop agent and proxy containers left by a process that died mid-run (for example after a reboot)."""
    listed = subprocess.run(
        ["podman", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, check=False
    )
    stale = [n for n in listed.stdout.split() if n.startswith(("agent-", "factory-proxy-"))]
    if stale:
        subprocess.run(["podman", "rm", "-f", *stale], capture_output=True, check=False)


def publish(cfg: Config, number: int, branch: str, base_sha: str, patch: str, title: str) -> str:
    """Create the branch from base_sha, apply the patch, commit and push. Returns the head sha."""
    work = cfg.work_dir / f"issue-{number}" / "repo"
    shutil.rmtree(work, ignore_errors=True)
    _git("clone", "--quiet", cfg.clone_url, str(work))
    _git("-C", str(work), "checkout", "--quiet", "-b", branch, base_sha)
    patch_file = work.parent / "change.patch"
    patch_file.write_text(patch)
    _git("-C", str(work), "apply", str(patch_file))
    _git("-C", str(work), "add", "-A")
    _git(
        "-C",
        str(work),
        "-c",
        f"user.name={cfg.git_name}",
        "-c",
        f"user.email={cfg.git_email}",
        "commit",
        "--quiet",
        "-m",
        f"{title}\n\nRefs #{number}\n\nCo-Authored-By: Claude Haiku 5.5 <noreply@anthropic.com>",
    )
    _git("-C", str(work), *_auth_args(cfg), "push", "--quiet", cfg.push_url, f"{branch}:refs/heads/{branch}")
    return _git("-C", str(work), "rev-parse", "HEAD").strip()


def _auth_args(cfg: Config) -> list[str]:
    # The token goes in a header for one command, never into the URL or the remote config.
    if not cfg.token or not cfg.push_url.startswith("https://github.com/"):
        return []
    creds = base64.b64encode(f"x-access-token:{cfg.token}".encode()).decode()
    return ["-c", f"http.extraHeader=Authorization: basic {creds}"]


def _git(*args: str) -> str:
    try:
        result = subprocess.run(["git", *args], check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        # Never echo the command: it may contain the auth header.
        raise RuntimeError(f"git failed with exit {exc.returncode}") from None
    return result.stdout
