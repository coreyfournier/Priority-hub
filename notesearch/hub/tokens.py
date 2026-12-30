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
        self.repo = db.repo("tokens")   # HubDB's TokenRepository (hub/repos/tokens.py)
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
        self.repo.add({"id": tid, "user_id": user, "name": name, "permissions": ",".join(perms), "hash": digest(token),
                       "source": "created", "created": now, "expires": now + days * 86400 if days else None})
        return self.get(user, tid), token

    def import_hash(self, user: int, name: str, token_hash: str, permissions, source: str) -> dict:
        """Move a token from .env in: by its hash, so the token itself never travels. Done again, it changes nothing
        (and never brings back one that was revoked)."""
        if len(token_hash or "") != 64 or any(c not in "0123456789abcdef" for c in token_hash):
            raise ValueError("hash must be a sha256 in hex")
        perms = clean_permissions(permissions)
        row = self.repo.by_hash(token_hash)
        if row:
            return self._public(row)
        tid = "tk_" + secrets.token_hex(6)
        self.repo.add({"id": tid, "user_id": user, "name": str(name)[:60], "permissions": ",".join(perms),
                       "hash": token_hash, "source": str(source)[:40], "created": time.time(), "expires": None})
        return self._public(self.repo.by_id(tid))

    def get(self, user: int, token_id: str) -> dict | None:
        r = self.repo.by_id(token_id, user)
        return self._public(r) if r else None

    def list(self, user: int) -> list[dict]:
        return [self._public(r) for r in self.repo.for_user(user)]

    def names(self) -> dict[str, str]:
        """Every token's name by id (for showing who made a change)."""
        return self.repo.names()

    def revoke(self, user: int, token_id: str) -> dict | None:
        return self.get(user, token_id) if self.repo.revoke(user, token_id, time.time()) else None

    def check(self, token: str) -> dict | None:
        """The token's person, id and permissions when it is good (not revoked, not expired), else None."""
        if not token or len(token) > 200:
            return None
        r = self.repo.by_hash(digest(token))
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
        self.repo.touch(token_id, now)

    # ------------------------------------------------------------ change log

    def log(self, user: int, token_id: str, via: str, action: str, target: str = "", detail: str = "") -> None:
        self.repo.log_change({"at": time.time(), "user_id": user, "token_id": token_id or "", "via": via or "service",
                              "action": action, "target": str(target)[:300], "detail": str(detail)[:500]})

    def changes(self, user: int, token_id: str | None = None, limit: int = 100, before: float | None = None) -> list[dict]:
        return self.repo.changes(user, token_id, before, max(1, min(int(limit), 500)))
