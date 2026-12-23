"""The repository list in SQLite (see hub/repositories.py).

The repos table is in code.db for now. Its code-indexing columns (indexed_commit ... code_message) are the code
module's: it writes them through its own store; this list only hands them back with each repository."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Protocol

from ...persistence import sqlite_migrate as migrate
from ...users import OWNER
from ..repositories import STATUSES, USER_FIELDS, repo_label

log = logging.getLogger("notesearch.hub")


class RepositoryList(Protocol):
    version: int          # the list changed: modules that publish it (code) publish again
    catalog_version: int  # settings changed: re-label ingested items in the sources snapshot
    path: Path            # the database file (modules that share it open their own connection)

    def repos(self, user: int = OWNER) -> list[dict]: ...
    def repo(self, key: str, user: int = OWNER) -> dict | None: ...
    def discovered(self, connector: str, repos: list[dict], user: int = OWNER) -> int: ...
    def update(self, keys: list[str], changes: dict, user: int = OWNER) -> list[dict]: ...
    def selected_repos(self, connector: str, user: int = OWNER) -> list[str]: ...
    def repo_counts(self, user: int = OWNER) -> dict[str, dict]: ...
    def annotation(self, key: str, user: int = OWNER) -> dict | None: ...
    def on_change(self, listener: Callable[[list[str], int], None]) -> None: ...
    def touched(self) -> None: ...  # a module changed something it publishes with the list


SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
    user_id        INTEGER NOT NULL,
    key            TEXT NOT NULL,         -- github:owner/name or ado:org/project/name
    connector      TEXT NOT NULL,
    host           TEXT NOT NULL,         -- github or ado
    full_name      TEXT NOT NULL,
    name           TEXT NOT NULL,
    web_url        TEXT NOT NULL DEFAULT '',
    default_branch TEXT NOT NULL DEFAULT '',
    archived       INTEGER NOT NULL DEFAULT 0,
    fork           INTEGER NOT NULL DEFAULT 0,
    source_description TEXT NOT NULL DEFAULT '',
    pushed_at      TEXT NOT NULL DEFAULT '',
    external       TEXT NOT NULL DEFAULT '{}',   -- host specifics, e.g. Azure DevOps repository id and project
    first_seen     REAL NOT NULL,
    last_seen      REAL NOT NULL,
    -- set on the Admin page
    searchable     INTEGER NOT NULL DEFAULT 0,
    index_code     INTEGER NOT NULL DEFAULT 1,
    aliases        TEXT NOT NULL DEFAULT '[]',
    description    TEXT NOT NULL DEFAULT '',
    project        TEXT NOT NULL DEFAULT '',
    version        TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'active',
    same_as        TEXT NOT NULL DEFAULT '',
    branch         TEXT NOT NULL DEFAULT '',   -- branch to index; empty means the host's default branch
    -- code indexing state (written by the code module)
    indexed_commit TEXT NOT NULL DEFAULT '',
    indexed_branch TEXT NOT NULL DEFAULT '',
    indexed_at     REAL,
    files          INTEGER NOT NULL DEFAULT 0,
    bytes          INTEGER NOT NULL DEFAULT 0,
    code_message   TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_id, key)
);
"""


class SqliteRepositoryList:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA busy_timeout = 10000")  # the code module writes the same file
        # each person's repositories are their own (two people may both have the same repository)
        migrate.add_users(self.conn, SCHEMA, ("repos",))
        self.lock = threading.RLock()
        self.version = 0
        self.catalog_version = 0
        self._listeners: list[Callable[[list[str], int], None]] = []

    def on_change(self, listener) -> None:
        """listener(keys, user) runs after settings of those repositories changed."""
        self._listeners.append(listener)

    def touched(self) -> None:
        with self.lock:
            self.version += 1

    def _row(self, r) -> dict:
        d = dict(r)
        d.pop("user_id", None)
        d["aliases"] = json.loads(d["aliases"] or "[]")
        d["external"] = json.loads(d["external"] or "{}")
        d["searchable"], d["index_code"] = bool(d["searchable"]), bool(d["index_code"])
        d["archived"], d["fork"] = bool(d["archived"]), bool(d["fork"])
        d["label"] = repo_label(d)
        return d

    def repos(self, user: int = OWNER) -> list[dict]:
        with self.lock:
            return [self._row(r) for r in self.conn.execute("SELECT * FROM repos WHERE user_id = ? ORDER BY host, "
                                                            "lower(full_name)", (user,))]

    def repo(self, key: str, user: int = OWNER) -> dict | None:
        with self.lock:
            r = self.conn.execute("SELECT * FROM repos WHERE user_id = ? AND key = ?", (user, key)).fetchone()
        return self._row(r) if r else None

    def discovered(self, connector: str, repos: list[dict], user: int = OWNER) -> int:
        """Upsert what a connector found; settings made on the Admin page are kept."""
        now = time.time()
        n = 0
        with self.lock:
            for r in repos:
                key = str(r.get("key") or "")
                if not re.fullmatch(r"(github|ado):[^\s]{3,300}", key):
                    continue
                self.conn.execute(
                    "INSERT INTO repos (user_id, key, connector, host, full_name, name, web_url, default_branch, archived, "
                    "fork, source_description, pushed_at, external, first_seen, last_seen) VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, key) DO UPDATE SET "
                    "connector = excluded.connector, full_name = excluded.full_name, name = excluded.name, "
                    "web_url = excluded.web_url, default_branch = excluded.default_branch, archived = excluded.archived, "
                    "fork = excluded.fork, source_description = excluded.source_description, "
                    "pushed_at = excluded.pushed_at, external = excluded.external, last_seen = excluded.last_seen",
                    (user, key, connector, key.split(":", 1)[0], str(r.get("full_name") or key.split(":", 1)[1])[:300],
                     str(r.get("name") or "")[:200], str(r.get("web_url") or "")[:500],
                     str(r.get("default_branch") or "")[:200], int(bool(r.get("archived"))), int(bool(r.get("fork"))),
                     str(r.get("description") or "")[:2000], str(r.get("pushed_at") or "")[:40],
                     json.dumps(r.get("external") or {}), now, now))
                n += 1
            self.conn.commit()
            self.version += 1
        return n

    def update(self, keys: list[str], changes: dict, user: int = OWNER) -> list[dict]:
        unknown = set(changes) - set(USER_FIELDS)
        if unknown:
            raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
        if not keys or not all(isinstance(k, str) for k in keys):
            raise ValueError("keys must be a list of repository keys")
        clean = {}
        for f in ("searchable", "index_code"):
            if f in changes:
                if not isinstance(changes[f], bool):
                    raise ValueError(f"{f} must be true or false")
                clean[f] = int(changes[f])
        if "aliases" in changes:
            a = changes["aliases"]
            if not isinstance(a, list) or not all(isinstance(x, str) for x in a):
                raise ValueError("aliases must be a list of names")
            clean["aliases"] = json.dumps([x.strip()[:120] for x in a if x.strip()][:20])
        if "branch" in changes:
            b = changes["branch"]
            if not isinstance(b, str) or (b.strip() and not re.fullmatch(r"[\w./\-+@]{1,200}", b.strip())):
                raise ValueError("branch must be a branch name, or empty for the default branch")
            clean["branch"] = b.strip().removeprefix("refs/heads/")
        for f, limit in (("description", 4000), ("project", 120), ("version", 40)):
            if f in changes:
                if not isinstance(changes[f], str):
                    raise ValueError(f"{f} must be text")
                clean[f] = changes[f].strip()[:limit]
        if "status" in changes:
            if changes["status"] not in STATUSES:
                raise ValueError(f"status must be one of {', '.join(STATUSES)}")
            clean["status"] = changes["status"]
        if "same_as" in changes:
            target = changes["same_as"] or ""
            if not isinstance(target, str) or (target and (target in keys or not self.repo(target, user))):
                raise ValueError("same_as must be the key of another known repository, or empty")
            clean["same_as"] = target
        with self.lock:
            for k in keys:
                if not self.repo(k, user):
                    raise ValueError(f"unknown repository {k}")
            sets = ", ".join(f"{f} = ?" for f in clean)
            if sets:
                self.conn.executemany(f"UPDATE repos SET {sets} WHERE user_id = ? AND key = ?",
                                      [(*clean.values(), user, k) for k in keys])
            self.conn.commit()
            self.version += 1
            self.catalog_version += 1
        for listener in self._listeners:
            try:
                listener(keys, user)
            except Exception:
                log.exception("a repository listener failed")
        return [self.repo(k, user) for k in keys]

    def selected_repos(self, connector: str, user: int = OWNER) -> list[str]:
        """Keys of this connector's repositories chosen for collecting (directly, or through a chosen "same as")."""
        with self.lock:
            return [r[0] for r in self.conn.execute(
                "SELECT r.key FROM repos r LEFT JOIN repos p ON p.user_id = r.user_id AND p.key = r.same_as "
                "WHERE r.user_id = ? AND r.connector = ? AND (r.searchable = 1 OR p.searchable = 1)", (user, connector))]

    def repo_counts(self, user: int = OWNER) -> dict[str, dict]:
        """connector -> {"found": repositories listed, "chosen": repositories chosen for collecting}."""
        with self.lock:
            return {r[0]: {"found": r[1], "chosen": r[2] or 0} for r in self.conn.execute(
                "SELECT connector, count(*), sum(searchable) FROM repos WHERE user_id = ? GROUP BY connector", (user,))}

    def annotation(self, key: str, user: int = OWNER) -> dict | None:
        r = self.repo(key, user)
        if not r:
            return None
        primary = self.repo(r["same_as"], user) if r["same_as"] else None
        return {"searchable": r["searchable"] or bool(primary and primary["searchable"]), "label": r["label"],
                "full_name": r["full_name"], "aliases": r["aliases"], "project": r["project"],
                "version": r["version"], "status": r["status"], "description": r["description"],
                "same_as": primary["label"] if primary else ""}
