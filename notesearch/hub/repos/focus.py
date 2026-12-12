"""Focus (priorities): per-item state, cached model ratings and summaries, when items first appeared, and the notes
written about them (hub/priority.py). Cached results are stored as JSON and handed out as Python values."""
from __future__ import annotations

import json
from typing import Protocol

from ...persistence.sqlite import SqliteDatabase


class FocusRepository(Protocol):
    def states(self, user: int) -> dict[str, dict]: ...  # key -> its row
    def set_state(self, user: int, key: str, fields: dict, at: float) -> None: ...
    def ratings(self, user: int, hashes: list[str]) -> dict[str, dict]: ...  # model ratings, by a hash of the item
    def save_ratings(self, user: int, results: dict[str, dict], at: float) -> None: ...
    def summary(self, user: int, text_hash: str) -> dict | None: ...
    def save_summary(self, user: int, text_hash: str, result: dict, at: float) -> None: ...
    def seen(self, user: int) -> dict[str, float]: ...  # key -> first seen
    def add_seen(self, user: int, items: list[tuple[str, str]], at: float, notified: float | None) -> None: ...
    def mark_notified(self, user: int, keys: list[str], at: float) -> None: ...
    def seen_since(self, user: int, since: float, limit: int) -> list[dict]: ...  # newest first
    def note_counts(self, user: int) -> dict[str, tuple]: ...  # key -> (notes, latest text, latest time)
    def add_note(self, user: int, key: str, title: str, text: str, at: float) -> int: ...
    def notes(self, user: int, key: str, words: list[str], limit: int, offset: int) -> tuple[list[dict], int]: ...
    def delete_note(self, user: int, note_id: int) -> bool: ...
    def all_notes(self, user: int) -> list[dict]: ...  # oldest first
    def done_between(self, user: int, start: float, end: float) -> list[dict]: ...  # key, title, done_at
    def notes_between(self, user: int, start: float, end: float) -> list[dict]: ...  # id, key, title, text, created
    def move_keys(self, user: int, moves: dict[str, str]) -> dict[str, int]: ...  # old key -> new key; rows moved
    # what each email or chat day says for Focus, worked out once per version of the item (hub/priority.py)
    def signals(self, user: int, item_ids: list[str]) -> dict[str, dict]: ...  # item id -> hash, fp, facts
    def save_signals(self, user: int, rows: list[dict]) -> None: ...  # item_id, hash, fp, occurred, facts
    def prune_signals(self, user: int, before: float) -> None: ...


SCHEMA = """
CREATE TABLE IF NOT EXISTS priority_state (
    user_id        INTEGER NOT NULL,
    key            TEXT NOT NULL,
    override_score REAL,              -- set by reordering
    band           TEXT,              -- set by hand: P1..P4
    pinned         INTEGER NOT NULL DEFAULT 0,
    snoozed_until  REAL,
    done           INTEGER NOT NULL DEFAULT 0,
    done_at        REAL,
    closed_as      TEXT NOT NULL DEFAULT '',  -- why it left Focus when done: '' (done) or 'duplicate' (nothing done)
    note           TEXT NOT NULL DEFAULT '',
    title          TEXT NOT NULL DEFAULT '',   -- kept for the history of done items
    updated        REAL NOT NULL,
    PRIMARY KEY (user_id, key)
);
CREATE TABLE IF NOT EXISTS priority_ai (
    user_id INTEGER NOT NULL,
    hash    TEXT NOT NULL,
    result  TEXT NOT NULL,
    created REAL NOT NULL,
    PRIMARY KEY (user_id, hash)
);
-- when each Focus item first appeared (for "new" markers and notifications)
CREATE TABLE IF NOT EXISTS priority_seen (
    user_id    INTEGER NOT NULL,
    key        TEXT NOT NULL,
    first_seen REAL NOT NULL,
    band       TEXT NOT NULL DEFAULT '',
    notified   REAL,
    PRIMARY KEY (user_id, key)
);
-- what you did about an item: a dated log, kept after the item leaves Focus (with its title, for recall)
CREATE TABLE IF NOT EXISTS priority_notes (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    key     TEXT NOT NULL,
    title   TEXT NOT NULL DEFAULT '',
    text    TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS priority_notes_key ON priority_notes (user_id, key, created);
-- short summaries of chats and emails, made when you open one in Focus (keyed by a hash of its text)
CREATE TABLE IF NOT EXISTS priority_summary (
    user_id INTEGER NOT NULL,
    hash    TEXT NOT NULL,
    result  TEXT NOT NULL,
    created REAL NOT NULL,
    PRIMARY KEY (user_id, hash)
);
"""
SIGNALS_SCHEMA = """
-- what an email or chat day says for Focus (a request? from whom? an alert?), worked out when it arrives or changes,
-- so the list doesn't reread every message each time; hash: the item's, fp: the settings and rules it was read with
CREATE TABLE IF NOT EXISTS focus_signals (
    user_id  INTEGER NOT NULL,
    item_id  TEXT NOT NULL,
    hash     TEXT NOT NULL,
    fp       TEXT NOT NULL,
    occurred REAL NOT NULL,
    facts    TEXT NOT NULL,
    PRIMARY KEY (user_id, item_id)
);
"""
TABLES = ("priority_state", "priority_ai", "priority_seen", "priority_notes", "priority_summary")
STATE_FIELDS = {"override_score", "band", "pinned", "snoozed_until", "done", "done_at", "closed_as", "note", "title",
                "updated"}


class SqliteFocus:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        db.migrate_users(SCHEMA, TABLES)
        db.add_columns({"priority_state": {"closed_as": "TEXT NOT NULL DEFAULT ''"}})
        db.script(SIGNALS_SCHEMA)

    def states(self, user: int) -> dict[str, dict]:
        return {r["key"]: r for r in self.db.rows("SELECT * FROM priority_state WHERE user_id = ?", (user,))}

    def set_state(self, user: int, key: str, fields: dict, at: float) -> None:
        bad = set(fields) - STATE_FIELDS
        if bad:
            raise ValueError(f"not a Focus state field: {sorted(bad)}")
        with self.db.tx() as c:
            c.execute("INSERT OR IGNORE INTO priority_state (user_id, key, updated) VALUES (?, ?, ?)", (user, key, at))
            if fields:
                c.execute(f"UPDATE priority_state SET {', '.join(f'{k} = ?' for k in fields)} WHERE user_id = ? "
                          "AND key = ?", (*fields.values(), user, key))

    def move_keys(self, user: int, moves: dict[str, str]) -> dict[str, int]:
        """Give items new keys (their to-do moved to another note), keeping what was done about them: state (unless
        the new key already has its own), when it was first seen (the earlier, so it isn't announced as new again)
        and its notes."""
        moved = {"state": 0, "seen": 0, "notes": 0}
        with self.db.tx() as c:
            for old, new in moves.items():
                if old == new:
                    continue
                moved["state"] += c.execute("UPDATE OR IGNORE priority_state SET key = ? WHERE user_id = ? AND key = ?",
                                            (new, user, old)).rowcount
                if c.execute("SELECT 1 FROM priority_seen WHERE user_id = ? AND key = ?", (user, old)).fetchone():
                    c.execute("DELETE FROM priority_seen WHERE user_id = ? AND key = ?", (user, new))
                    moved["seen"] += c.execute("UPDATE priority_seen SET key = ? WHERE user_id = ? AND key = ?",
                                               (new, user, old)).rowcount
                moved["notes"] += c.execute("UPDATE priority_notes SET key = ? WHERE user_id = ? AND key = ?",
                                            (new, user, old)).rowcount
        return moved

    def ratings(self, user: int, hashes: list[str]) -> dict[str, dict]:
        if not hashes:
            return {}
        return {r["hash"]: json.loads(r["result"]) for r in self.db.rows(
            f"SELECT hash, result FROM priority_ai WHERE user_id = ? AND hash IN ({','.join('?' * len(hashes))})",
            [user, *hashes])}

    def save_ratings(self, user: int, results: dict[str, dict], at: float) -> None:
        with self.db.tx() as c:
            c.executemany("INSERT OR REPLACE INTO priority_ai (user_id, hash, result, created) VALUES (?, ?, ?, ?)",
                          [(user, h, json.dumps(r), at) for h, r in results.items()])

    def summary(self, user: int, text_hash: str) -> dict | None:
        r = self.db.value("SELECT result FROM priority_summary WHERE user_id = ? AND hash = ?", (user, text_hash))
        return json.loads(r) if r else None

    def save_summary(self, user: int, text_hash: str, result: dict, at: float) -> None:
        self.db.run("INSERT OR REPLACE INTO priority_summary (user_id, hash, result, created) VALUES (?, ?, ?, ?)",
                    (user, text_hash, json.dumps(result), at))

    def seen(self, user: int) -> dict[str, float]:
        return {r["key"]: r["first_seen"] for r in self.db.rows("SELECT key, first_seen FROM priority_seen WHERE "
                                                                "user_id = ?", (user,))}

    def add_seen(self, user: int, items: list[tuple[str, str]], at: float, notified: float | None) -> None:
        with self.db.tx() as c:
            c.executemany("INSERT OR IGNORE INTO priority_seen (user_id, key, first_seen, band, notified) "
                          "VALUES (?, ?, ?, ?, ?)", [(user, key, at, band, notified) for key, band in items])

    def mark_notified(self, user: int, keys: list[str], at: float) -> None:
        with self.db.tx() as c:
            c.executemany("UPDATE priority_seen SET notified = ? WHERE user_id = ? AND key = ?",
                          [(at, user, k) for k in keys])

    def seen_since(self, user: int, since: float, limit: int) -> list[dict]:
        return self.db.rows("SELECT key, first_seen, band FROM priority_seen WHERE user_id = ? AND first_seen > ? "
                            "ORDER BY first_seen DESC LIMIT ?", (user, since, limit))

    def note_counts(self, user: int) -> dict[str, tuple]:
        return {r["key"]: (r["n"], r["latest"], r["at"]) for r in self.db.rows(
            "SELECT key, count(*) AS n, (SELECT text FROM priority_notes p2 WHERE p2.user_id = p.user_id AND "
            "p2.key = p.key ORDER BY created DESC, id DESC LIMIT 1) AS latest, max(created) AS at FROM priority_notes p "
            "WHERE user_id = ? GROUP BY key", (user,))}

    def add_note(self, user: int, key: str, title: str, text: str, at: float) -> int:
        with self.db.tx() as c:
            return c.execute("INSERT INTO priority_notes (user_id, key, title, text, created) VALUES (?, ?, ?, ?, ?)",
                             (user, key, title, text, at)).lastrowid

    def notes(self, user: int, key: str, words: list[str], limit: int, offset: int) -> tuple[list[dict], int]:
        where, args = ["user_id = ?"], [user]
        if key:
            where.append("key = ?")
            args.append(key)
        for w in words:
            where.append("(text LIKE ? OR title LIKE ?)")
            args += [f"%{w}%", f"%{w}%"]
        sql = " WHERE " + " AND ".join(where)
        total = self.db.value(f"SELECT count(*) FROM priority_notes{sql}", args, 0)
        rows = self.db.rows(f"SELECT id, key, title, text, created FROM priority_notes{sql} ORDER BY created DESC, "
                            "id DESC LIMIT ? OFFSET ?", args + [limit, offset])
        return rows, total

    def delete_note(self, user: int, note_id: int) -> bool:
        return self.db.run("DELETE FROM priority_notes WHERE user_id = ? AND id = ?", (user, note_id)) > 0

    def all_notes(self, user: int) -> list[dict]:
        return self.db.rows("SELECT id, key, title, text, created FROM priority_notes WHERE user_id = ? ORDER BY id",
                            (user,))

    def done_between(self, user: int, start: float, end: float) -> list[dict]:
        # closed as a duplicate (closed_as) isn't work done
        return self.db.rows("SELECT key, title, done_at FROM priority_state WHERE user_id = ? AND done = 1 AND "
                            "closed_as = '' AND done_at >= ? AND done_at < ?", (user, start, end))

    def signals(self, user: int, item_ids: list[str]) -> dict[str, dict]:
        out = {}
        for i in range(0, len(item_ids), 500):
            part = item_ids[i:i + 500]
            for r in self.db.rows(f"SELECT item_id, hash, fp, facts FROM focus_signals WHERE user_id = ? AND item_id IN "
                                  f"({','.join('?' * len(part))})", (user, *part)):
                out[r["item_id"]] = {"hash": r["hash"], "fp": r["fp"], "facts": json.loads(r["facts"])}
        return out

    def save_signals(self, user: int, rows: list[dict]) -> None:
        with self.db.tx() as c:
            c.executemany("INSERT OR REPLACE INTO focus_signals (user_id, item_id, hash, fp, occurred, facts) "
                          "VALUES (?, ?, ?, ?, ?, ?)",
                          [(user, r["item_id"], r["hash"], r["fp"], r["occurred"], json.dumps(r["facts"])) for r in rows])

    def prune_signals(self, user: int, before: float) -> None:
        self.db.run("DELETE FROM focus_signals WHERE user_id = ? AND occurred < ?", (user, before))

    def notes_between(self, user: int, start: float, end: float) -> list[dict]:
        return self.db.rows("SELECT id, key, title, text, created FROM priority_notes WHERE user_id = ? AND "
                            "created >= ? AND created < ?", (user, start, end))
