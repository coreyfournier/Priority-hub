"""Access tokens per person, and the change log.

A token belongs to one person and says what it may do (PERMISSIONS). Only its SHA-256 is stored; the token itself is
shown once, when it is made. The search/MCP server asks the hub whether a token is good (POST /tokens/check) and
remembers the answer for a minute, so revoking takes effect within a minute.

The change log records every change made to a person's data with the token (or the way: web, mcp, ingest) that made
it. It is append-only: triggers refuse updates and deletes, so the history can't be rewritten.
"""
from __future__ import annotations  # Tokens.list would otherwise hide list[...] in the annotations below it

import hashlib
import secrets
import threading
import time

PERMISSIONS = {
    "read": "Search and read",
    "write": "Create and edit notes (never delete)",
    "ingest": "Send items (collectors and agents)",
}
EXPIRY_DAYS = (0, 30, 90, 365)        # 0: never
TOUCH_EVERY = 60                      # seconds between "last used" writes per token
PREFIX = "ph_"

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


def digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def clean_permissions(value) -> list[str]:
    if isinstance(value, str):
        value = [p.strip() for p in value.split(",")]
    if not isinstance(value, list) or not value:
        raise ValueError(f"permissions: choose at least one of {', '.join(PERMISSIONS)}")
    out = sorted({str(p) for p in value})
    bad = [p for p in out if p not in PERMISSIONS]
    if bad:
        raise ValueError(f"unknown permission {bad[0]!r}; choose from {', '.join(PERMISSIONS)}")
    if "write" in out and "read" not in out:
        raise ValueError("write needs read too: an agent has to read a note to edit it safely")
    return out


class Tokens:
    def __init__(self, db):
        self.db = db                    # HubDB: its connection and lock
        db.conn.executescript(SCHEMA)
        db.conn.commit()
        self._touched: dict[str, float] = {}
        self._touch_lock = threading.Lock()

    # ------------------------------------------------------------ tokens

    @staticmethod
    def _public(r) -> dict:
        now = time.time()
        status = "revoked" if r["revoked"] else "expired" if r["expires"] and r["expires"] <= now else "active"
        return {"id": r["id"], "user_id": r["user_id"], "name": r["name"], "permissions": r["permissions"].split(","),
                "source": r["source"], "created": r["created"], "expires": r["expires"], "last_used": r["last_used"],
                "revoked": r["revoked"], "status": status}

    def create(self, user: int, name, permissions, expires_days=0) -> tuple[dict, str]:
        """A new token: (its details, the token itself, which is never shown again)."""
        name = str(name or "").strip()
        if not 1 <= len(name) <= 60:
            raise ValueError("name: 1 to 60 characters, e.g. 'Work PC collector'")
        perms = clean_permissions(permissions)
        try:
            days = int(expires_days or 0)
        except (TypeError, ValueError):
            raise ValueError("expires_days must be a number")
        if days not in EXPIRY_DAYS:
            raise ValueError(f"expires_days must be one of {', '.join(map(str, EXPIRY_DAYS))} (0: never)")
        token = PREFIX + secrets.token_urlsafe(32)
        tid = "tk_" + secrets.token_hex(6)
        now = time.time()
        with self.db.lock:
            self.db.conn.execute("INSERT INTO api_tokens (id, user_id, name, permissions, hash, source, created, expires) "
                                 "VALUES (?, ?, ?, ?, ?, 'created', ?, ?)",
                                 (tid, user, name, ",".join(perms), digest(token), now, now + days * 86400 if days else None))
            self.db.conn.commit()
        return self.get(user, tid), token

    def import_hash(self, user: int, name: str, token_hash: str, permissions, source: str) -> dict:
        """Move a token from .env in: by its hash, so the token itself never travels. Done again, it changes nothing
        (and never brings back one that was revoked)."""
        if len(token_hash or "") != 64 or any(c not in "0123456789abcdef" for c in token_hash):
            raise ValueError("hash must be a sha256 in hex")
        perms = clean_permissions(permissions)
        with self.db.lock:
            row = self.db.conn.execute("SELECT * FROM api_tokens WHERE hash = ?", (token_hash,)).fetchone()
            if row:
                return self._public(row)
            tid = "tk_" + secrets.token_hex(6)
            self.db.conn.execute("INSERT INTO api_tokens (id, user_id, name, permissions, hash, source, created) "
                                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                                 (tid, user, str(name)[:60], ",".join(perms), token_hash, str(source)[:40], time.time()))
            self.db.conn.commit()
            return self._public(self.db.conn.execute("SELECT * FROM api_tokens WHERE id = ?", (tid,)).fetchone())

    def get(self, user: int, token_id: str) -> dict | None:
        with self.db.lock:
            r = self.db.conn.execute("SELECT * FROM api_tokens WHERE id = ? AND user_id = ?", (token_id, user)).fetchone()
        return self._public(r) if r else None

    def list(self, user: int) -> list[dict]:
        with self.db.lock:
            rows = self.db.conn.execute("SELECT * FROM api_tokens WHERE user_id = ? ORDER BY revoked IS NOT NULL, "
                                        "created DESC", (user,)).fetchall()
        return [self._public(r) for r in rows]

    def names(self) -> dict[str, str]:
        """Every token's name by id (for showing who made a change)."""
        with self.db.lock:
            return dict(self.db.conn.execute("SELECT id, name FROM api_tokens").fetchall())

    def revoke(self, user: int, token_id: str) -> dict | None:
        with self.db.lock:
            n = self.db.conn.execute("UPDATE api_tokens SET revoked = ? WHERE id = ? AND user_id = ? AND revoked IS NULL",
                                     (time.time(), token_id, user)).rowcount
            self.db.conn.commit()
        return self.get(user, token_id) if n else None

    def check(self, token: str) -> dict | None:
        """The token's person, id and permissions when it is good (not revoked, not expired), else None."""
        if not token or len(token) > 200:
            return None
        with self.db.lock:
            r = self.db.conn.execute("SELECT * FROM api_tokens WHERE hash = ?", (digest(token),)).fetchone()
        if r is None or r["revoked"] or (r["expires"] and r["expires"] <= time.time()):
            return None
        self._touch(r["id"])
        return {"user": r["user_id"], "token_id": r["id"], "name": r["name"], "permissions": r["permissions"].split(",")}

    def _touch(self, token_id: str) -> None:
        """'Last used', written at most once a minute per token so busy agents don't keep the database busy."""
        now = time.time()
        with self._touch_lock:
            if now - self._touched.get(token_id, 0) < TOUCH_EVERY:
                return
            self._touched[token_id] = now
        with self.db.lock:
            self.db.conn.execute("UPDATE api_tokens SET last_used = ? WHERE id = ?", (now, token_id))
            self.db.conn.commit()

    # ------------------------------------------------------------ change log

    def log(self, user: int, token_id: str, via: str, action: str, target: str = "", detail: str = "") -> None:
        with self.db.lock:
            self.db.conn.execute("INSERT INTO changes (at, user_id, token_id, via, action, target, detail) "
                                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                                 (time.time(), user, token_id or "", via or "service", action, str(target)[:300],
                                  str(detail)[:500]))
            self.db.conn.commit()

    def changes(self, user: int, token_id: str | None = None, limit: int = 100, before: float | None = None) -> list[dict]:
        q, args = "SELECT * FROM changes WHERE user_id = ?", [user]
        if token_id is not None:
            q += " AND token_id = ?"
            args.append(token_id)
        if before:
            q += " AND at < ?"
            args.append(before)
        q += " ORDER BY at DESC, id DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self.db.lock:
            return [dict(r) for r in self.db.conn.execute(q, args).fetchall()]
