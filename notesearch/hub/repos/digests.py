"""Chat summaries for the Today page (hub/digest.py). seen, chats and result are stored as JSON and handed out as
Python values."""
from __future__ import annotations

import json
from typing import Protocol

from ...persistence.sqlite import SqliteDatabase

JSON_FIELDS = ("seen", "chats", "result")


class DigestRepository(Protocol):
    def for_day(self, user: int, day: str, limit: int) -> list[dict]: ...  # newest first
    def get(self, user: int, digest_id: str) -> dict | None: ...
    def latest(self, user: int, day: str, status: str, since: float = 0) -> dict | None: ...
    def add(self, user: int, digest: dict) -> None: ...
    def update(self, user: int, digest_id: str, fields: dict) -> None: ...


SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_digests (
    user_id  INTEGER NOT NULL,
    id       TEXT NOT NULL,
    day      TEXT NOT NULL,              -- YYYY-MM-DD
    prev_id  TEXT NOT NULL DEFAULT '',   -- the summary this one updates ('' = the day's first)
    status   TEXT NOT NULL,              -- running, done, failed
    upto     TEXT NOT NULL DEFAULT '',   -- HH:MM: the time it was asked for (the day's end for a past day)
    since    TEXT NOT NULL DEFAULT '',   -- HH:MM of the summary it updates
    seen     TEXT NOT NULL DEFAULT '{}', -- chat item id -> lines read so far (this one and the ones before)
    chats    TEXT NOT NULL DEFAULT '{}', -- label (C1, C2 ...) -> {item_id, title}
    result   TEXT NOT NULL DEFAULT '{}', -- {headline, changes, topics}
    new_messages INTEGER NOT NULL DEFAULT 0,
    model    TEXT NOT NULL DEFAULT '',
    error    TEXT NOT NULL DEFAULT '',
    created  REAL NOT NULL,
    finished REAL,
    PRIMARY KEY (user_id, id)
);
CREATE INDEX IF NOT EXISTS chat_digests_day ON chat_digests (user_id, day, created);
"""
COLUMNS = {"id", "day", "prev_id", "status", "upto", "since", "seen", "chats", "result", "new_messages", "model",
           "error", "created", "finished"}


def _out(r: dict | None) -> dict | None:
    if r is None:
        return None
    for k in JSON_FIELDS:
        r[k] = json.loads(r[k] or "{}")
    r.pop("user_id", None)
    return r


class SqliteDigests:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        db.migrate_users(SCHEMA, ())

    def for_day(self, user: int, day: str, limit: int) -> list[dict]:
        return [_out(r) for r in self.db.rows("SELECT * FROM chat_digests WHERE user_id = ? AND day = ? "
                                              "ORDER BY created DESC LIMIT ?", (user, day, limit))]

    def get(self, user: int, digest_id: str) -> dict | None:
        return _out(self.db.row("SELECT * FROM chat_digests WHERE user_id = ? AND id = ?", (user, digest_id)))

    def latest(self, user: int, day: str, status: str, since: float = 0) -> dict | None:
        return _out(self.db.row("SELECT * FROM chat_digests WHERE user_id = ? AND day = ? AND status = ? AND "
                                "created > ? ORDER BY created DESC LIMIT 1", (user, day, status, since)))

    def add(self, user: int, digest: dict) -> None:
        self.update(user, None, digest)

    def update(self, user: int, digest_id: str | None, fields: dict) -> None:
        bad = set(fields) - COLUMNS
        if bad:
            raise ValueError(f"not a chat summary field: {sorted(bad)}")
        values = {k: json.dumps(v, ensure_ascii=False) if k in JSON_FIELDS else v for k, v in fields.items()}
        if digest_id is None:  # a new one
            cols = ["user_id", *values]
            self.db.run(f"INSERT INTO chat_digests ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                        (user, *values.values()))
        else:
            self.db.run(f"UPDATE chat_digests SET {', '.join(f'{k} = ?' for k in values)} WHERE user_id = ? AND id = ?",
                        (*values.values(), user, digest_id))
