"""Imported items (emails, chat days, meetings, transcripts, PRs, ...) as features read them.

The items table itself is created and written by HubDB (hub/store.py) as collectors push; this repository is the
read side the features use."""
from __future__ import annotations

from typing import Protocol

from ...persistence.sqlite import SqliteDatabase

TIMELINE_COLUMNS = "item_id, connector, kind, title, body, format, url, container, people, occurred, metadata, received"


class ItemRepository(Protocol):
    def exists(self, user: int, item_id: str) -> bool: ...
    def between(self, user: int, start: float, end: float) -> list[dict]: ...  # by time, oldest first
    def chat_days(self, user: int, day: str) -> list[dict]: ...  # every chat's item for one day, oldest first
    def get(self, user: int, item_id: str) -> dict | None: ...
    def of_kind(self, user: int, kind: str) -> list[dict]: ...  # item_id, title, body, url, container, occurred, metadata
    def messages_since(self, user: int, kinds: tuple, since: float, limit: int) -> list[dict]: ...  # newest first
    def message_heads(self, user: int, kinds: tuple, since: float, limit: int) -> list[dict]: ...
    # item_id, kind, hash, occurred: the same messages without their text, newest first
    def messages(self, user: int, item_ids: list[str]) -> list[dict]: ...  # as messages_since, by id
    def stats(self, user: int) -> tuple: ...  # (how many, when the last arrived): changes when anything arrives
    def body_tail(self, user: int, item_id: str, chars: int) -> str: ...  # the end of an item's text ('' if none)
    def of_kind_since(self, user: int, kind: str, since: float, with_body: bool = False) -> list[dict]: ...
    # item_id, title, container, metadata, occurred (and body)


class SqliteItems:
    def __init__(self, db: SqliteDatabase):
        self.db = db

    def exists(self, user: int, item_id: str) -> bool:
        return self.db.value("SELECT 1 FROM items WHERE user_id = ? AND item_id = ?", (user, item_id)) is not None

    def between(self, user: int, start: float, end: float) -> list[dict]:
        return self.db.rows(f"SELECT {TIMELINE_COLUMNS} FROM items WHERE user_id = ? AND occurred >= ? AND "
                            "occurred < ? ORDER BY occurred", (user, start, end))

    def get(self, user: int, item_id: str) -> dict | None:
        return self.db.row("SELECT * FROM items WHERE user_id = ? AND item_id = ?", (user, item_id))

    def of_kind(self, user: int, kind: str) -> list[dict]:
        return self.db.rows("SELECT item_id, title, body, url, container, occurred, metadata FROM items WHERE "
                            "user_id = ? AND kind = ?", (user, kind))

    def messages_since(self, user: int, kinds: tuple, since: float, limit: int) -> list[dict]:
        return self.db.rows(f"SELECT item_id, kind, title, body, url, people, occurred, container FROM items WHERE "
                            f"user_id = ? AND kind IN ({','.join('?' * len(kinds))}) AND occurred >= ? "
                            "ORDER BY occurred DESC LIMIT ?", (user, *kinds, since, limit))

    def message_heads(self, user: int, kinds: tuple, since: float, limit: int) -> list[dict]:
        return self.db.rows(f"SELECT item_id, kind, hash, occurred FROM items WHERE user_id = ? AND kind IN "
                            f"({','.join('?' * len(kinds))}) AND occurred >= ? ORDER BY occurred DESC LIMIT ?",
                            (user, *kinds, since, limit))

    def messages(self, user: int, item_ids: list[str]) -> list[dict]:
        out = []
        for i in range(0, len(item_ids), 500):
            part = item_ids[i:i + 500]
            out += self.db.rows(f"SELECT item_id, kind, title, body, url, people, occurred, container, hash FROM items "
                                f"WHERE user_id = ? AND item_id IN ({','.join('?' * len(part))})", (user, *part))
        return out

    def stats(self, user: int) -> tuple:
        r = self.db.row("SELECT count(*) AS n, max(received) AS last FROM items WHERE user_id = ?", (user,))
        return (r["n"], r["last"])

    def body_tail(self, user: int, item_id: str, chars: int) -> str:
        return self.db.value("SELECT substr(body, ?) FROM items WHERE user_id = ? AND item_id = ?",
                             (-int(chars), user, item_id), "")

    def of_kind_since(self, user: int, kind: str, since: float, with_body: bool = False) -> list[dict]:
        return self.db.rows(f"SELECT item_id, title, container, metadata, occurred{', body' if with_body else ''} "
                            "FROM items WHERE user_id = ? AND kind = ? AND occurred >= ?", (user, kind, since))

    def chat_days(self, user: int, day: str) -> list[dict]:
        # a chat's item is titled "<chat> (YYYY-MM-DD)"
        return self.db.rows("SELECT item_id, title, body, url, people, container, received FROM items WHERE "
                            "user_id = ? AND kind = 'chat' AND title LIKE ? ORDER BY occurred", (user, f"% ({day})"))
