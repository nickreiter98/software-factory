"""Per-issue state in SQLite. Survives reboots: a restart resumes from the stored status."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Statuses, in the order an issue normally moves through them:
#   queued         needs a spec check (new issue, or a human answered a question)
#   question       the spec check asked something; waiting for a human reply
#   ready          spec check passed; needs the first build
#   building       a build is running (round 1 or a fix round)
#   reviewing      a PR exists for the head in `head_sha`; review is pending
#   fixing         review rejected in round 1; needs a fix build with the feedback
#   pr_open        review approved `head_sha`; waiting for CI
#   ci_green       CI passed on the PR head; the merge queue may take it (if auto_merge is on)
#   ci_failed      CI failed; a human decides
#   review_failed  review rejected in two rounds; a human decides
#   hold           protected paths, or a merge rule blocked it; a human decides
#   merged         merged by the merge queue
#   failed         sandbox produced nothing, or an error happened
TERMINAL = ("ci_failed", "review_failed", "hold", "merged", "failed")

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
                 extra TEXT NOT NULL DEFAULT '{}',
                 updated_at TEXT NOT NULL)"""
        )
        # Older databases lack the newer columns: add them in place.
        names = {row["name"] for row in self.db.execute("PRAGMA table_info(issues)")}
        if "attempts" not in names:
            self.db.execute("ALTER TABLE issues ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        if "extra" not in names:
            self.db.execute("ALTER TABLE issues ADD COLUMN extra TEXT NOT NULL DEFAULT '{}'")
        self.db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.db.commit()

    def get(self, number: int) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM issues WHERE number = ?", (number,)).fetchone()
        return _decode(row) if row else None

    def set(self, number: int, status: str, **fields: Any) -> None:
        """Set the status and any columns given. `extra` is merged into the stored JSON, not replaced."""
        current = self.get(number) or {}
        row: dict[str, Any] = {"status": status}
        for column in COLUMNS[1:]:
            default = 0 if column == "attempts" else None
            row[column] = fields.get(column, current.get(column, default))
        extra = {**current.get("extra", {}), **fields.get("extra", {})}
        row["extra"] = json.dumps(extra)
        row["updated_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        self.db.execute(
            """INSERT INTO issues (number, status, branch, pr, head_sha, note, attempts, extra, updated_at)
               VALUES (:n, :status, :branch, :pr, :head_sha, :note, :attempts, :extra, :updated_at)
               ON CONFLICT(number) DO UPDATE SET status=:status, branch=:branch, pr=:pr,
                 head_sha=:head_sha, note=:note, attempts=:attempts, extra=:extra, updated_at=:updated_at""",
            {"n": number, **row},
        )
        self.db.commit()

    def with_status(self, status: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM issues WHERE status = ? ORDER BY number", (status,))
        return [_decode(r) for r in rows]

    def all(self) -> list[dict[str, Any]]:
        return [_decode(r) for r in self.db.execute("SELECT * FROM issues ORDER BY number")]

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


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["extra"] = json.loads(data.get("extra") or "{}")
    return data
