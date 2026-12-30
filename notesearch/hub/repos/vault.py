"""The vault's stored values (hub/vault.py encrypts and decrypts them; nothing here sees a secret in the clear)."""
from __future__ import annotations

import time
from typing import Protocol

from ...persistence.sqlite import SqliteDatabase


class VaultRepository(Protocol):
    def get(self, user: int, name: str) -> dict | None: ...  # {kid, nonce, ct}
    def put(self, user: int, name: str, kid: str, nonce: bytes, ct: bytes) -> None: ...
    def delete(self, user: int, name: str) -> None: ...
    def delete_prefix(self, user: int, prefix: str) -> None: ...
    def names(self, user: int, prefix: str) -> list[str]: ...
    def not_under(self, kid: str) -> list[dict]: ...  # every value encrypted with another key: {user_id, name, kid, nonce, ct}


SCHEMA = """
CREATE TABLE IF NOT EXISTS vault (
    user_id INTEGER NOT NULL,
    name    TEXT NOT NULL,          -- what it is: connector/<name>/<secret>, mqtt/password
    kid     TEXT NOT NULL,          -- which master key encrypted it (hub/vault.py key_id), never the key
    nonce   BLOB NOT NULL,
    ct      BLOB NOT NULL,          -- AES-256-GCM, bound to user_id and name
    updated REAL NOT NULL,
    PRIMARY KEY (user_id, name)
);
"""


class SqliteVault:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        db.script(SCHEMA)

    def get(self, user: int, name: str) -> dict | None:
        return self.db.row("SELECT kid, nonce, ct FROM vault WHERE user_id = ? AND name = ?", (user, name))

    def put(self, user: int, name: str, kid: str, nonce: bytes, ct: bytes) -> None:
        self.db.run("INSERT INTO vault (user_id, name, kid, nonce, ct, updated) VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (user_id, name) DO UPDATE SET kid = excluded.kid, nonce = excluded.nonce, "
                    "ct = excluded.ct, updated = excluded.updated", (user, name, kid, nonce, ct, time.time()))

    def delete(self, user: int, name: str) -> None:
        self.db.run("DELETE FROM vault WHERE user_id = ? AND name = ?", (user, name))

    def delete_prefix(self, user: int, prefix: str) -> None:
        self.db.run("DELETE FROM vault WHERE user_id = ? AND substr(name, 1, ?) = ?", (user, len(prefix), prefix))

    def names(self, user: int, prefix: str) -> list[str]:
        return [r["name"] for r in self.db.rows("SELECT name FROM vault WHERE user_id = ? AND substr(name, 1, ?) = ?",
                                                (user, len(prefix), prefix))]

    def not_under(self, kid: str) -> list[dict]:
        return self.db.rows("SELECT user_id, name, kid, nonce, ct FROM vault WHERE kid != ?", (kid,))
