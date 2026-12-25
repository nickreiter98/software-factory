"""Per-issue state in SQLite. Survives reboots: a restart resumes from the stored status."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Statuses:
#   building   sandbox run in progress
#   pr_open    branch pushed and PR opened; waiting for CI
#   ci_green   CI passed; a human merges
#   ci_failed  CI failed; a human decides
#   hold       patch touches protected paths; a human decides
#   failed     sandbox produced nothing, or an error happened
TERMINAL = ("ci_green", "ci_failed", "hold", "failed")


class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS issues (
                 number INTEGER PRIMARY KEY,
                 status TEXT NOT NULL,
                 branch TEXT,
                 pr INTEGER,
                 head_sha TEXT,
                 note TEXT,
                 updated_at TEXT NOT NULL)"""
        )
        self.db.commit()

    def get(self, number: int) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM issues WHERE number = ?", (number,)).fetchone()
        return dict(row) if row else None

    def set(self, number: int, status: str, **fields: Any) -> None:
        current = self.get(number) or {}
        row = {
            "status": status,
            "branch": fields.get("branch", current.get("branch")),
            "pr": fields.get("pr", current.get("pr")),
            "head_sha": fields.get("head_sha", current.get("head_sha")),
            "note": fields.get("note", current.get("note")),
            "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        self.db.execute(
            """INSERT INTO issues (number, status, branch, pr, head_sha, note, updated_at)
               VALUES (:n, :status, :branch, :pr, :head_sha, :note, :updated_at)
               ON CONFLICT(number) DO UPDATE SET status=:status, branch=:branch, pr=:pr,
                 head_sha=:head_sha, note=:note, updated_at=:updated_at""",
            {"n": number, **row},
        )
        self.db.commit()

    def with_status(self, status: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM issues WHERE status = ? ORDER BY number", (status,))
        return [dict(r) for r in rows]

    def all(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT * FROM issues ORDER BY number")]
