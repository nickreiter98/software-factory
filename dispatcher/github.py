"""Minimal GitHub REST client (standard library only)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Protocol


class GitHubAPI(Protocol):
    def list_issues(self, label: str) -> list[dict[str, Any]]: ...
    def branch_sha(self, branch: str) -> str: ...
    def create_pr(self, head: str, base: str, title: str, body: str) -> dict[str, Any]: ...
    def comment(self, number: int, body: str) -> int: ...
    def issue(self, number: int) -> dict[str, Any]: ...
    def issue_comments(self, number: int) -> list[dict[str, Any]]: ...
    def pull_files(self, number: int) -> list[dict[str, Any]]: ...
    def check_runs(self, sha: str) -> list[dict[str, Any]]: ...
    def pull(self, number: int) -> dict[str, Any]: ...
    def behind_by(self, base: str, sha: str) -> int: ...
    def update_branch(self, number: int) -> None: ...
    def merge_pr(self, number: int, sha: str, title: str) -> None: ...
    def issue_labels(self, number: int) -> set[str]: ...


class GitHub:
    def __init__(self, repo: str, token: str | None, api_base: str = "https://api.github.com"):
        if token is None:
            raise RuntimeError("no GitHub token configured")
        self.repo = repo
        self.token = token
        self.api_base = api_base

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"{self.api_base}{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            # Report the call and status only; never the headers, which carry the token.
            raise RuntimeError(f"GitHub {method} {path} failed: HTTP {exc.code}") from None
        return json.loads(raw) if raw else None

    def list_issues(self, label: str) -> list[dict[str, Any]]:
        issues = self._request("GET", f"/repos/{self.repo}/issues?labels={label}&state=open&per_page=50")
        # The issues endpoint also returns pull requests; the factory only builds issues.
        return [i for i in issues if "pull_request" not in i]

    def branch_sha(self, branch: str) -> str:
        ref = self._request("GET", f"/repos/{self.repo}/git/ref/heads/{branch}")
        return str(ref["object"]["sha"])

    def create_pr(self, head: str, base: str, title: str, body: str) -> dict[str, Any]:
        pr: dict[str, Any] = self._request(
            "POST", f"/repos/{self.repo}/pulls", {"title": title, "head": head, "base": base, "body": body}
        )
        return pr

    def comment(self, number: int, body: str) -> int:
        data = self._request("POST", f"/repos/{self.repo}/issues/{number}/comments", {"body": body})
        return int(data["id"])

    def issue(self, number: int) -> dict[str, Any]:
        issue: dict[str, Any] = self._request("GET", f"/repos/{self.repo}/issues/{number}")
        return issue

    def issue_comments(self, number: int) -> list[dict[str, Any]]:
        data = self._request("GET", f"/repos/{self.repo}/issues/{number}/comments?per_page=100")
        return list(data or [])

    def pull_files(self, number: int) -> list[dict[str, Any]]:
        data = self._request("GET", f"/repos/{self.repo}/pulls/{number}/files?per_page=100")
        return list(data or [])

    def check_runs(self, sha: str) -> list[dict[str, Any]]:
        data = self._request("GET", f"/repos/{self.repo}/commits/{sha}/check-runs")
        return list(data.get("check_runs", []))

    def pull(self, number: int) -> dict[str, Any]:
        pr: dict[str, Any] = self._request("GET", f"/repos/{self.repo}/pulls/{number}")
        return pr

    def behind_by(self, base: str, sha: str) -> int:
        data = self._request("GET", f"/repos/{self.repo}/compare/{base}...{sha}")
        return int(data["behind_by"])

    def update_branch(self, number: int) -> None:
        self._request("PUT", f"/repos/{self.repo}/pulls/{number}/update-branch", {})

    def merge_pr(self, number: int, sha: str, title: str) -> None:
        # sha pins the merge to the reviewed head: GitHub refuses if the branch moved since.
        self._request(
            "PUT",
            f"/repos/{self.repo}/pulls/{number}/merge",
            {"merge_method": "squash", "sha": sha, "commit_title": title},
        )

    def issue_labels(self, number: int) -> set[str]:
        issue = self._request("GET", f"/repos/{self.repo}/issues/{number}")
        return {label["name"] for label in issue.get("labels", [])}
