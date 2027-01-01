"""What each person asked to be remembered: short facts and preferences Ask (and other assistants, through the MCP
server) see in later conversations (hub/memory.py)."""
from __future__ import annotations

from typing import Protocol

from ...persistence.sqlite import SqliteDatabase


class MemoryRepository(Protocol):
    def list(self, user: int) -> list[dict]: ...  # id, text, source, ask_id, created, updated; newest first
    def get(self, user: int, memory_id: str) -> dict | None: ...
    def add(self, user: int, memory: dict) -> None: ...  # id, text, source, ask_id, created
    def update(self, user: int, memory_id: str, text: str, at: float) -> None: ...
    def delete(self, user: int, memory_id: str) -> None: ...
    def count(self, user: int) -> int: ...


SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    user_id  INTEGER NOT NULL,
    id       TEXT NOT NULL,
    text     TEXT NOT NULL,
    source   TEXT NOT NULL DEFAULT '',   -- who saved it: ask, mcp (another assistant) or settings (the person)
    ask_id   TEXT NOT NULL DEFAULT '',   -- the Ask question that saved it
    created  REAL NOT NULL,
    updated  REAL NOT NULL,
    PRIMARY KEY (user_id, id)
);
"""


class SqliteMemories:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        db.script(SCHEMA)

    @staticmethod
    def _out(r: dict | None) -> dict | None:
        if r is not None:
            r.pop("user_id", None)
        return r

    def list(self, user: int) -> list[dict]:
        return [self._out(r) for r in self.db.rows(
            "SELECT * FROM memories WHERE user_id = ? ORDER BY updated DESC, created DESC", (user,))]

    def get(self, user: int, memory_id: str) -> dict | None:
        return self._out(self.db.row("SELECT * FROM memories WHERE user_id = ? AND id = ?", (user, memory_id)))

    def add(self, user: int, memory: dict) -> None:
        self.db.run("INSERT INTO memories (user_id, id, text, source, ask_id, created, updated) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (user, memory["id"], memory["text"], memory.get("source", ""), memory.get("ask_id", ""),
                     memory["created"], memory["created"]))

    def update(self, user: int, memory_id: str, text: str, at: float) -> None:
        self.db.run("UPDATE memories SET text = ?, updated = ? WHERE user_id = ? AND id = ?",
                    (text, at, user, memory_id))

    def delete(self, user: int, memory_id: str) -> None:
        self.db.run("DELETE FROM memories WHERE user_id = ? AND id = ?", (user, memory_id))

    def count(self, user: int) -> int:
        return self.db.value("SELECT count(*) FROM memories WHERE user_id = ?", (user,), 0)
