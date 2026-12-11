"""Which meeting an imported item belongs with on the Today page (hub/day.py)."""
from __future__ import annotations

from typing import Protocol

from ...persistence.sqlite import SqliteDatabase


class DayLinkRepository(Protocol):
    def for_day(self, user: int, day: str) -> dict[str, str]: ...  # item id -> target
    def set(self, user: int, item_id: str, day: str, target: str, at: float) -> None: ...
    def clear(self, user: int, item_id: str) -> None: ...
    def stats(self, user: int, day: str) -> tuple: ...  # (how many, when the last was made): changes with any link


SCHEMA = """
CREATE TABLE IF NOT EXISTS day_links (
    user_id INTEGER NOT NULL,
    item_id TEXT NOT NULL,   -- an imported item (a recording's summary or transcript, a chat day, an email, a PR ...)
    day     TEXT NOT NULL,
    target  TEXT NOT NULL,      -- the meeting's key, or "section:<heading>" for your own timed note, or "none"
    created REAL NOT NULL,
    PRIMARY KEY (user_id, item_id)
);
"""


class SqliteDayLinks:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        db.migrate_users(SCHEMA, ("day_links",))

    def for_day(self, user: int, day: str) -> dict[str, str]:
        return {r["item_id"]: r["target"] for r in self.db.rows(
            "SELECT item_id, target FROM day_links WHERE user_id = ? AND day = ?", (user, day))}

    def set(self, user: int, item_id: str, day: str, target: str, at: float) -> None:
        self.db.run("INSERT INTO day_links (user_id, item_id, day, target, created) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (user_id, item_id) DO UPDATE SET day = excluded.day, target = excluded.target, "
                    "created = excluded.created", (user, item_id, day, target, at))

    def stats(self, user: int, day: str) -> tuple:
        r = self.db.row("SELECT count(*) AS n, max(created) AS last FROM day_links WHERE user_id = ? AND day = ?",
                        (user, day))
        return (r["n"], r["last"])

    def clear(self, user: int, item_id: str) -> None:
        self.db.run("DELETE FROM day_links WHERE user_id = ? AND item_id = ?", (user, item_id))
