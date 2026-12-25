"""Per-issue state in SQLite. Survives reboots: a restart resumes from the stored status."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Statuses:
#   queued     waiting for a slot (new issue, or a build interrupted by a restart)
#   building   sandbox run in progress
#   waiting    the agent hit its usage limit; retried after the pause
#   pr_open    branch pushed and PR opened; waiting for CI
#   ci_green   CI passed on the PR head; the merge queue may take it
#   ci_failed  CI failed; a human decides
#   hold       patch touches protected paths; a human decides
#   merged     merged by the merge queue (only when auto_merge is on)
#   failed     sandbox produced nothing, or an error happened
TERMINAL = ("ci_green", "ci_failed", "hold", "merged", "failed")

COLUMNS = ("status", "branch", "pr", "head_sha", "note", "attempts")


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
                 attempts INTEGER NOT NULL DEFAULT 0,
                 updated_at TEXT NOT NULL)"""
        )
        # Databases from M2 have no attempts column: add it in place.
        names = {row["name"] for row in self.db.execute("PRAGMA table_info(issues)")}
        if "attempts" not in names:
            self.db.execute("ALTER TABLE issues ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        self.db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.db.commit()

    def get(self, number: int) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM issues WHERE number = ?", (number,)).fetchone()
        return dict(row) if row else None

    def set(self, number: int, status: str, **fields: Any) -> None:
        current = self.get(number) or {}
        row: dict[str, Any] = {"status": status}
        for column in COLUMNS[1:]:
            row[column] = fields.get(column, current.get(column, 0 if column == "attempts" else None))
        row["updated_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        self.db.execute(
            """INSERT INTO issues (number, status, branch, pr, head_sha, note, attempts, updated_at)
               VALUES (:n, :status, :branch, :pr, :head_sha, :note, :attempts, :updated_at)
               ON CONFLICT(number) DO UPDATE SET status=:status, branch=:branch, pr=:pr,
                 head_sha=:head_sha, note=:note, attempts=:attempts, updated_at=:updated_at""",
            {"n": number, **row},
        )
        self.db.commit()

    def with_status(self, status: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM issues WHERE status = ? ORDER BY number", (status,))
        return [dict(r) for r in rows]

    def all(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT * FROM issues ORDER BY number")]

    def get_meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.db.commit()
