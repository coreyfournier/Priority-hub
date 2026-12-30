"""Time metrics: a day's activities, worked out from that day's items and kept until what they came from changes
(hub/metrics.py). people and counts are stored as JSON and handed out as Python values."""
from __future__ import annotations

import json
from typing import Protocol

from ...persistence.sqlite import SqliteDatabase


class ActivityRepository(Protocol):
    def fingerprint(self, user: int, day: str) -> str | None: ...  # what the stored rows were built from
    def replace_day(self, user: int, day: str, rows: list[dict], fingerprint: str, at: float) -> None: ...
    def for_day(self, user: int, day: str) -> list[dict]: ...  # by start time


SCHEMA = """
CREATE TABLE IF NOT EXISTS activities (
    user_id INTEGER NOT NULL,
    id      TEXT NOT NULL,
    day     TEXT NOT NULL,
    kind    TEXT NOT NULL,            -- meeting, chat, pr_review, pr_own, pr_merged, pr_touched
    item_id TEXT NOT NULL DEFAULT '',
    start   REAL NOT NULL,
    end     REAL NOT NULL,            -- = start when not known
    title   TEXT NOT NULL DEFAULT '',
    people  TEXT NOT NULL DEFAULT '[]',
    engaged INTEGER NOT NULL DEFAULT 0,  -- you took part (wrote, voted, pushed); meetings: a sign you were there
    counts  TEXT NOT NULL DEFAULT '{}',  -- what the minutes are worked out from
    basis   TEXT NOT NULL DEFAULT 'estimated',  -- recorded, scheduled or estimated
    PRIMARY KEY (user_id, id)
);
CREATE INDEX IF NOT EXISTS activities_day ON activities (user_id, day, start);
CREATE TABLE IF NOT EXISTS activity_days (
    user_id     INTEGER NOT NULL,
    day         TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    built       REAL NOT NULL,
    PRIMARY KEY (user_id, day)
);
"""


class SqliteActivities:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        db.script(SCHEMA)

    def fingerprint(self, user: int, day: str) -> str | None:
        return self.db.value("SELECT fingerprint FROM activity_days WHERE user_id = ? AND day = ?", (user, day))

    def replace_day(self, user: int, day: str, rows: list[dict], fingerprint: str, at: float) -> None:
        with self.db.tx() as c:
            c.execute("DELETE FROM activities WHERE user_id = ? AND day = ?", (user, day))
            c.executemany(
                "INSERT OR REPLACE INTO activities (user_id, id, day, kind, item_id, start, end, title, people, engaged, "
                "counts, basis) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(user, r["id"], day, r["kind"], r.get("item_id", ""), r["start"], r["end"], r.get("title", ""),
                  json.dumps(r.get("people", [])), int(r.get("engaged", False)), json.dumps(r.get("counts", {})),
                  r.get("basis", "estimated")) for r in rows])
            c.execute("INSERT OR REPLACE INTO activity_days (user_id, day, fingerprint, built) VALUES (?, ?, ?, ?)",
                      (user, day, fingerprint, at))

    def for_day(self, user: int, day: str) -> list[dict]:
        return [r | {"people": json.loads(r["people"]), "counts": json.loads(r["counts"])}
                for r in self.db.rows("SELECT * FROM activities WHERE user_id = ? AND day = ? ORDER BY start",
                                      (user, day))]
