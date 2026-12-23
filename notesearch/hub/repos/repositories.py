"""The repository list in hub.db (see hub/repositories.py): each organization's repositories, as connectors discover
them, with the settings its admins give them.

Before organizations the list was in code.db, one per person (user_id); copy_legacy moves it here once, each person's
rows to the organization made from their data."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Callable, Protocol

from ...persistence.sqlite import SqliteDatabase

log = logging.getLogger("notesearch.hub")

STATUSES = ("active", "legacy", "deprecated", "archived")
USER_FIELDS = ("searchable", "index_code", "aliases", "description", "project", "version", "status", "same_as",
               "branch")


def repo_label(r: dict) -> str:
    """A repository as people know it: first alias, else its name; plus version when set."""
    aliases = r["aliases"] if isinstance(r["aliases"], list) else json.loads(r["aliases"] or "[]")
    label = aliases[0] if aliases else r["name"]
    return f"{label} {r['version']}".strip() if r.get("version") else label


class RepositoryList(Protocol):
    version: int          # the list changed: modules that publish it (code) publish again
    catalog_version: int  # settings changed: re-label ingested items in the sources snapshot

    def repos(self, org: int) -> list[dict]: ...
    def repos_for(self, user: int) -> list[dict]: ...      # every organization the person is in (each row: org)
    def all_repos(self) -> list[dict]: ...                 # everyone's (for publishing)
    def repo(self, key: str, org: int) -> dict | None: ...
    def find(self, key: str, user: int) -> dict | None: ...  # in the person's organizations (the first one)
    def discovered(self, org: int, connector: str, connector_user: int, repos: list[dict]) -> int: ...
    def update(self, org: int, keys: list[str], changes: dict) -> list[dict]: ...
    def selected_repos(self, org: int, connector: str, connector_user: int) -> list[str]: ...
    def repo_counts(self, connector_user: int) -> dict[str, dict]: ...
    def annotation(self, key: str, user: int) -> dict | None: ...
    def on_change(self, listener: Callable[[int, list[str]], None]) -> None: ...
    def touched(self) -> None: ...
    def legacy_users(self, path: Path) -> list[int]: ...
    def copy_legacy(self, path: Path, org_of: Callable[[int], int]) -> int: ...


SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
    org_id         INTEGER NOT NULL,
    key            TEXT NOT NULL,         -- github:owner/name or ado:org/project/name
    connector      TEXT NOT NULL,         -- the connector that found it (names are per person: see connector_user)
    connector_user INTEGER NOT NULL,      -- whose connector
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
    -- set by the organization's admins
    searchable     INTEGER NOT NULL DEFAULT 0,
    index_code     INTEGER NOT NULL DEFAULT 1,
    aliases        TEXT NOT NULL DEFAULT '[]',
    description    TEXT NOT NULL DEFAULT '',
    project        TEXT NOT NULL DEFAULT '',
    version        TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'active',
    same_as        TEXT NOT NULL DEFAULT '',
    branch         TEXT NOT NULL DEFAULT '',   -- branch to index; empty means the host's default branch
    PRIMARY KEY (org_id, key)
);
CREATE INDEX IF NOT EXISTS repos_connector ON repos (connector_user, connector);
"""
COPIED = ("key", "connector", "host", "full_name", "name", "web_url", "default_branch", "archived", "fork",
          "source_description", "pushed_at", "external", "first_seen", "last_seen", "searchable", "index_code",
          "aliases", "description", "project", "version", "status", "same_as", "branch")


class SqliteRepositoryList:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        db.script(SCHEMA)
        self.version = 0
        self.catalog_version = 0
        self._listeners: list[Callable[[int, list[str]], None]] = []

    def on_change(self, listener) -> None:
        """listener(org, keys) runs after settings of those repositories changed."""
        self._listeners.append(listener)

    def touched(self) -> None:
        self.version += 1

    @staticmethod
    def _row(r: dict) -> dict:
        d = dict(r)
        d["org"] = d.pop("org_id")
        d["aliases"] = json.loads(d["aliases"] or "[]")
        d["external"] = json.loads(d["external"] or "{}")
        d["searchable"], d["index_code"] = bool(d["searchable"]), bool(d["index_code"])
        d["archived"], d["fork"] = bool(d["archived"]), bool(d["fork"])
        d["label"] = repo_label(d)
        return d

    def repos(self, org: int) -> list[dict]:
        return [self._row(r) for r in self.db.rows("SELECT * FROM repos WHERE org_id = ? ORDER BY host, "
                                                   "lower(full_name)", (org,))]

    def repos_for(self, user: int) -> list[dict]:
        return [self._row(r) for r in self.db.rows(
            "SELECT r.*, o.name AS org_name FROM repos r JOIN org_members m ON m.org_id = r.org_id AND m.user_id = ? "
            "JOIN orgs o ON o.id = r.org_id ORDER BY r.org_id, r.host, lower(r.full_name)", (user,))]

    def all_repos(self) -> list[dict]:
        return [self._row(r) for r in self.db.rows("SELECT * FROM repos ORDER BY org_id, host, lower(full_name)")]

    def repo(self, key: str, org: int) -> dict | None:
        r = self.db.row("SELECT * FROM repos WHERE org_id = ? AND key = ?", (org, key))
        return self._row(r) if r else None

    def find(self, key: str, user: int) -> dict | None:
        r = self.db.row("SELECT r.* FROM repos r JOIN org_members m ON m.org_id = r.org_id AND m.user_id = ? "
                        "WHERE r.key = ? ORDER BY r.org_id LIMIT 1", (user, key))
        return self._row(r) if r else None

    def discovered(self, org: int, connector: str, connector_user: int, repos: list[dict]) -> int:
        """Upsert what a connector found; settings made by the organization's admins are kept."""
        now = time.time()
        n = 0
        with self.db.tx() as c:
            for r in repos:
                key = str(r.get("key") or "")
                if not re.fullmatch(r"(github|ado):[^\s]{3,300}", key):
                    continue
                c.execute(
                    "INSERT INTO repos (org_id, key, connector, connector_user, host, full_name, name, web_url, "
                    "default_branch, archived, fork, source_description, pushed_at, external, first_seen, last_seen) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (org_id, key) DO UPDATE SET "
                    "connector = excluded.connector, connector_user = excluded.connector_user, "
                    "full_name = excluded.full_name, name = excluded.name, "
                    "web_url = excluded.web_url, default_branch = excluded.default_branch, archived = excluded.archived, "
                    "fork = excluded.fork, source_description = excluded.source_description, "
                    "pushed_at = excluded.pushed_at, external = excluded.external, last_seen = excluded.last_seen",
                    (org, key, connector, connector_user, key.split(":", 1)[0],
                     str(r.get("full_name") or key.split(":", 1)[1])[:300],
                     str(r.get("name") or "")[:200], str(r.get("web_url") or "")[:500],
                     str(r.get("default_branch") or "")[:200], int(bool(r.get("archived"))), int(bool(r.get("fork"))),
                     str(r.get("description") or "")[:2000], str(r.get("pushed_at") or "")[:40],
                     json.dumps(r.get("external") or {}), now, now))
                n += 1
        self.version += 1
        return n

    def update(self, org: int, keys: list[str], changes: dict) -> list[dict]:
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
            if not isinstance(target, str) or (target and (target in keys or not self.repo(target, org))):
                raise ValueError("same_as must be the key of another repository of the organization, or empty")
            clean["same_as"] = target
        for k in keys:
            if not self.repo(k, org):
                raise ValueError(f"unknown repository {k}")
        if clean:
            sets = ", ".join(f"{f} = ?" for f in clean)
            with self.db.tx() as c:
                c.executemany(f"UPDATE repos SET {sets} WHERE org_id = ? AND key = ?",
                              [(*clean.values(), org, k) for k in keys])
        self.version += 1
        self.catalog_version += 1
        for listener in self._listeners:
            try:
                listener(org, keys)
            except Exception:
                log.exception("a repository listener failed")
        return [self.repo(k, org) for k in keys]

    def selected_repos(self, org: int, connector: str, connector_user: int) -> list[str]:
        """Keys of this connector's repositories chosen for collecting (directly, or through a chosen "same as")."""
        return [r["key"] for r in self.db.rows(
            "SELECT r.key FROM repos r LEFT JOIN repos p ON p.org_id = r.org_id AND p.key = r.same_as "
            "WHERE r.org_id = ? AND r.connector = ? AND r.connector_user = ? AND (r.searchable = 1 OR p.searchable = 1)",
            (org, connector, connector_user))]

    def repo_counts(self, connector_user: int) -> dict[str, dict]:
        """A person's connectors -> {"found": repositories listed, "chosen": repositories chosen for collecting}."""
        return {r["connector"]: {"found": r["found"], "chosen": r["chosen"] or 0} for r in self.db.rows(
            "SELECT connector, count(*) AS found, sum(searchable) AS chosen FROM repos WHERE connector_user = ? "
            "GROUP BY connector", (connector_user,))}

    def annotation(self, key: str, user: int) -> dict | None:
        r = self.find(key, user)
        if not r:
            return None
        primary = self.repo(r["same_as"], r["org"]) if r["same_as"] else None
        return {"searchable": r["searchable"] or bool(primary and primary["searchable"]), "label": r["label"],
                "full_name": r["full_name"], "aliases": r["aliases"], "project": r["project"],
                "version": r["version"], "status": r["status"], "description": r["description"],
                "same_as": primary["label"] if primary else ""}

    # ------------------------------------------------------------ moving the list from code.db (once)

    @staticmethod
    def _legacy(path: Path):
        """code.db's list from before organizations, when it is there and still has people's rows."""
        if not path.exists():
            return None
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        cols = [r[1] for r in conn.execute("PRAGMA table_info(repos)")]
        if "user_id" not in cols:
            conn.close()
            return None
        return conn

    def legacy_users(self, path: Path) -> list[int]:
        conn = self._legacy(path)
        if conn is None:
            return []
        try:
            return [r[0] for r in conn.execute("SELECT DISTINCT user_id FROM repos ORDER BY user_id")]
        finally:
            conn.close()

    def copy_legacy(self, path: Path, org_of: Callable[[int], int]) -> int:
        """Copy code.db's per-person list here, each person's rows into org_of(person). Only when this list is still
        empty, so it runs once; code.db's table is left for the code module, which takes its indexing state from it."""
        if self.db.value("SELECT count(*) FROM repos", default=0):
            return 0
        conn = self._legacy(path)
        if conn is None:
            return 0
        try:
            rows = [dict(r) for r in conn.execute("SELECT * FROM repos")]
        finally:
            conn.close()
        with self.db.tx() as c:
            for r in rows:
                c.execute(f"INSERT OR IGNORE INTO repos (org_id, connector_user, {', '.join(COPIED)}) VALUES "
                          f"({', '.join('?' * (len(COPIED) + 2))})",
                          (org_of(r["user_id"]), r["user_id"], *[r[k] for k in COPIED]))
        self.version += 1
        self.catalog_version += 1
        log.info("moved %d repositories from code.db to hub.db", len(rows))
        return len(rows)
