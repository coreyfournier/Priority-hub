"""Automated reports posted in chats: each message that matched a watched report, and what the model read from it
(hub/reports.py). result is stored as JSON and handed out as a Python value (None until read)."""
from __future__ import annotations

import json
from typing import Protocol

from ...persistence.sqlite import SqliteDatabase


class ReportRunRepository(Protocol):
    def hashes_since(self, user: int, since: float) -> dict[str, str]: ...  # key -> text hash
    def save(self, user: int, runs: list[dict], at: float) -> None: ...  # new or changed text: unread again
    def unread(self, user: int, limit: int) -> list[dict]: ...  # oldest first
    def set_result(self, user: int, key: str, result: dict) -> None: ...
    def report_of(self, user: int, key: str) -> str | None: ...
    def read_runs(self, user: int, report: str) -> list[dict]: ...  # key, day, at, result; oldest first
    def last_result_before(self, user: int, report: str, before: float) -> dict | None: ...
    def latest_per_report(self, user: int, since_day: str) -> list[dict]: ...  # with the chat's title, url, people


SCHEMA = """
CREATE TABLE IF NOT EXISTS report_runs (
    user_id INTEGER NOT NULL,
    key     TEXT NOT NULL,      -- item:<item_id>#HH:MM (the chat day and the message's time)
    report  TEXT NOT NULL,      -- the watched text it matched
    day     TEXT NOT NULL,      -- YYYY-MM-DD
    at      REAL NOT NULL,      -- when it was posted
    hash    TEXT NOT NULL,      -- of its text: read again when the text changes (e.g. the card's contents arrive later)
    text    TEXT NOT NULL,
    result  TEXT,               -- JSON from the model; NULL until read
    created REAL NOT NULL,
    PRIMARY KEY (user_id, key)
);
CREATE INDEX IF NOT EXISTS report_runs_report ON report_runs (user_id, report, day);
"""


class SqliteReportRuns:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        db.migrate_users(SCHEMA, ("report_runs",))

    def hashes_since(self, user: int, since: float) -> dict[str, str]:
        return {r["key"]: r["hash"] for r in self.db.rows("SELECT key, hash FROM report_runs WHERE user_id = ? AND "
                                                          "at >= ?", (user, since))}

    def save(self, user: int, runs: list[dict], at: float) -> None:
        with self.db.tx() as c:
            for r in runs:
                c.execute("INSERT INTO report_runs (user_id, key, report, day, at, hash, text, result, created) VALUES "
                          "(?, ?, ?, ?, ?, ?, ?, NULL, ?) ON CONFLICT (user_id, key) DO UPDATE SET "
                          "report = excluded.report, hash = excluded.hash, text = excluded.text, result = NULL",
                          (user, r["key"], r["report"], r["day"], r["at"], r["hash"], r["text"], at))

    def unread(self, user: int, limit: int) -> list[dict]:
        return self.db.rows("SELECT key, report, day, at, text FROM report_runs WHERE user_id = ? AND result IS NULL "
                            "ORDER BY at LIMIT ?", (user, limit))

    def set_result(self, user: int, key: str, result: dict) -> None:
        self.db.run("UPDATE report_runs SET result = ? WHERE user_id = ? AND key = ?", (json.dumps(result), user, key))

    def report_of(self, user: int, key: str) -> str | None:
        return self.db.value("SELECT report FROM report_runs WHERE user_id = ? AND key = ?", (user, key))

    def read_runs(self, user: int, report: str) -> list[dict]:
        return [r | {"result": json.loads(r["result"])} for r in self.db.rows(
            "SELECT key, day, at, result FROM report_runs WHERE user_id = ? AND report = ? AND result IS NOT NULL "
            "ORDER BY at", (user, report))]

    def last_result_before(self, user: int, report: str, before: float) -> dict | None:
        r = self.db.value("SELECT result FROM report_runs WHERE user_id = ? AND report = ? AND at < ? AND "
                          "result IS NOT NULL ORDER BY at DESC LIMIT 1", (user, report, before))
        return json.loads(r) if r else None

    def latest_per_report(self, user: int, since_day: str) -> list[dict]:
        # the key is item:<item_id>#HH:MM: the chat item is the part between "item:" and "#"
        return self.db.rows(
            "SELECT r.key, r.report, r.day, r.text, i.title, i.url, i.people FROM report_runs r JOIN items i ON "
            "i.user_id = r.user_id AND i.item_id = substr(r.key, 6, instr(r.key, '#') - 6) WHERE r.user_id = ? AND "
            "r.day >= ? AND r.at = (SELECT max(at) FROM report_runs WHERE user_id = r.user_id AND report = r.report) "
            "ORDER BY r.at DESC", (user, since_day))
