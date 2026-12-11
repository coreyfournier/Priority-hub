"""Access tokens and the append-only change log (see hub/tokens.py for what they mean)."""
from __future__ import annotations

from typing import Protocol

from ...persistence.sqlite import SqliteDatabase


class TokenRepository(Protocol):
    def add(self, token: dict) -> None: ...
    def by_id(self, token_id: str, user: int | None = None) -> dict | None: ...
    def by_hash(self, token_hash: str) -> dict | None: ...
    def for_user(self, user: int) -> list[dict]: ...  # active first, then newest first
    def names(self) -> dict[str, str]: ...
    def revoke(self, user: int, token_id: str, at: float) -> bool: ...
    def touch(self, token_id: str, at: float) -> None: ...
    def log_change(self, change: dict) -> None: ...
    def changes(self, user: int, token_id: str | None, before: float | None, limit: int) -> list[dict]: ...


SCHEMA = """
CREATE TABLE IF NOT EXISTS api_tokens (
    id          TEXT PRIMARY KEY,          -- tk_ + 12 hex: shown in the change log, never secret
    user_id     INTEGER NOT NULL,
    name        TEXT NOT NULL,
    permissions TEXT NOT NULL,             -- comma separated, from PERMISSIONS
    hash        TEXT NOT NULL UNIQUE,      -- sha256 of the token
    source      TEXT NOT NULL DEFAULT 'created',   -- created, or env:<NAME> for one moved in from .env
    created     REAL NOT NULL,
    expires     REAL,
    last_used   REAL,
    revoked     REAL
);
CREATE INDEX IF NOT EXISTS api_tokens_user ON api_tokens (user_id, created);
CREATE TABLE IF NOT EXISTS changes (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    at       REAL NOT NULL,
    user_id  INTEGER NOT NULL,
    token_id TEXT NOT NULL DEFAULT '',     -- the token that made the change, '' when none (the web UI)
    via      TEXT NOT NULL,                -- web, mcp, ingest, service
    action   TEXT NOT NULL,                -- note.create, note.append, items.upsert, token.revoke, ...
    target   TEXT NOT NULL DEFAULT '',     -- the record: a note id, a connector, a token id
    detail   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS changes_token ON changes (token_id, at);
CREATE INDEX IF NOT EXISTS changes_user ON changes (user_id, at);
CREATE TRIGGER IF NOT EXISTS changes_no_update BEFORE UPDATE ON changes
    BEGIN SELECT RAISE(ABORT, 'the change log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS changes_no_delete BEFORE DELETE ON changes
    BEGIN SELECT RAISE(ABORT, 'the change log is append-only'); END;
"""


class SqliteTokens:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        db.script(SCHEMA)

    def add(self, token: dict) -> None:
        cols = ("id", "user_id", "name", "permissions", "hash", "source", "created", "expires")
        self.db.run(f"INSERT INTO api_tokens ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                    [token.get(c) for c in cols])

    def by_id(self, token_id: str, user: int | None = None) -> dict | None:
        if user is None:
            return self.db.row("SELECT * FROM api_tokens WHERE id = ?", (token_id,))
        return self.db.row("SELECT * FROM api_tokens WHERE id = ? AND user_id = ?", (token_id, user))

    def by_hash(self, token_hash: str) -> dict | None:
        return self.db.row("SELECT * FROM api_tokens WHERE hash = ?", (token_hash,))

    def for_user(self, user: int) -> list[dict]:
        return self.db.rows("SELECT * FROM api_tokens WHERE user_id = ? ORDER BY revoked IS NOT NULL, created DESC",
                            (user,))

    def names(self) -> dict[str, str]:
        return {r["id"]: r["name"] for r in self.db.rows("SELECT id, name FROM api_tokens")}

    def revoke(self, user: int, token_id: str, at: float) -> bool:
        return self.db.run("UPDATE api_tokens SET revoked = ? WHERE id = ? AND user_id = ? AND revoked IS NULL",
                           (at, token_id, user)) > 0

    def touch(self, token_id: str, at: float) -> None:
        self.db.run("UPDATE api_tokens SET last_used = ? WHERE id = ?", (at, token_id))

    def log_change(self, change: dict) -> None:
        cols = ("at", "user_id", "token_id", "via", "action", "target", "detail")
        self.db.run(f"INSERT INTO changes ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                    [change[c] for c in cols])

    def changes(self, user: int, token_id: str | None, before: float | None, limit: int) -> list[dict]:
        q, args = "SELECT * FROM changes WHERE user_id = ?", [user]
        if token_id is not None:
            q += " AND token_id = ?"
            args.append(token_id)
        if before:
            q += " AND at < ?"
            args.append(before)
        q += " ORDER BY at DESC, id DESC LIMIT ?"
        args.append(limit)
        return self.db.rows(q, args)
