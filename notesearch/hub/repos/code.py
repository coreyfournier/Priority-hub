"""code.db in SQLite: the repository catalog and the repositories' code (see hub/code.py). Code search is a separate
index (repos/code_index.py) that this store keeps in step as files arrive and go.

A code snapshot is a copy of code.db (a SQLite backup, which the search server opens read-only) and of the index."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Protocol

from ...persistence import sqlite_migrate as migrate
from ...users import OWNER
from ..code import MAX_FILE_CHARS, STATUSES, USER_FIELDS, repo_label  # noqa: F401


log = logging.getLogger("notesearch.hub")


class CodeRepository(Protocol):
    version: int          # code or catalog changed: publish a new code snapshot
    catalog_version: int  # catalog changed: re-annotate ingested items in the sources snapshot
    syncs: dict

    def repos(self, user: int = OWNER) -> list[dict]: ...
    def repo(self, key: str, user: int = OWNER) -> dict | None: ...
    def discovered(self, connector: str, repos: list[dict], user: int = OWNER) -> int: ...
    def update(self, keys: list[str], changes: dict, user: int = OWNER) -> list[dict]: ...
    def selected_repos(self, connector: str, user: int = OWNER) -> list[str]: ...
    def repo_counts(self, user: int = OWNER) -> dict[str, dict]: ...
    def code_repos(self, connector: str, user: int = OWNER) -> list[dict]: ...
    def annotation(self, key: str, user: int = OWNER) -> dict | None: ...
    def begin(self, connector: str, key: str, commit: str, user: int = OWNER) -> str: ...
    def add_files(self, sync: str, files: list[dict], user: int = OWNER) -> int: ...
    def end(self, sync: str, message: str = "", user: int = OWNER) -> dict: ...
    def code_problem(self, key: str, message: str, user: int = OWNER) -> None: ...
    def publish(self, dest: Path) -> None: ...  # a folder: code.db and the search index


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
    -- code indexing state
    indexed_commit TEXT NOT NULL DEFAULT '',
    indexed_branch TEXT NOT NULL DEFAULT '',
    indexed_at     REAL,
    files          INTEGER NOT NULL DEFAULT 0,
    bytes          INTEGER NOT NULL DEFAULT 0,
    code_message   TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_id, key)
);
CREATE TABLE IF NOT EXISTS files (
    id       INTEGER PRIMARY KEY,
    user_id  INTEGER NOT NULL,
    repo     TEXT NOT NULL,
    path     TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT '',
    size     INTEGER NOT NULL,
    content  TEXT NOT NULL,
    sync     TEXT NOT NULL DEFAULT '',
    UNIQUE (user_id, repo, path)
);
"""


class SqliteCodeStore:
    def __init__(self, path: Path, index=None):
        """index: the code search index to keep in step (a CodeIndexWriter, repos/code_index.py); None: no search."""
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        # each person's repositories and code are their own (two people may both have the same repository)
        migrate.add_users(self.conn, SCHEMA, ("repos", "files"))
        self._drop_fts()
        self.lock = threading.RLock()
        self.version = 0          # code or catalog changed: publish a new code snapshot
        self.catalog_version = 0  # catalog changed: re-annotate ingested items in the sources snapshot
        self.syncs: dict[str, dict] = {}
        self.index = index
        self.index_ready = threading.Event()
        if index is not None:
            threading.Thread(target=self._check_index, name="code-index", daemon=True).start()
        else:
            self.index_ready.set()

    def _drop_fts(self) -> None:
        """code.db from before the search index moved out: its SQLite full-text table goes (and the space with it)."""
        if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'files_fts'").fetchone():
            log.info("code.db: dropping the old full-text table (code search has its own index now)")
            for trigger in ("files_ai", "files_ad", "files_au"):
                self.conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            self.conn.execute("DROP TABLE files_fts")
            self.conn.commit()
            self.conn.execute("VACUUM")

    # ------------------------------------------------------------ the search index

    def _files_for_index(self, where: str = "", args=()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            f"SELECT id, user_id AS user, repo, path, language, content FROM files {where}", args)]

    def _check_index(self) -> None:
        """Rebuild the search index from code.db when it was never built (or built differently), or when it holds a
        different number of files (a restart in the middle of a sync)."""
        from ...repos.code_index import INDEX_VERSION
        try:
            with self.lock:
                files = self.conn.execute("SELECT count(*) FROM files").fetchone()[0]
            if self.index.version() == INDEX_VERSION and self.index.count() == files:
                return
            log.info("rebuilding the code search index from code.db (%d files)", files)
            started = time.monotonic()
            self.index.reset()
            last = 0
            while True:  # in batches, so memory stays small and syncs aren't held up
                with self.lock:
                    batch = self._files_for_index("WHERE id > ? ORDER BY id LIMIT 500", (last,))
                if not batch:
                    break
                self.index.put(batch)
                last = batch[-1]["id"]
            self.index.mark_built()
            with self.lock:
                self.version += 1  # publish a snapshot with it
            log.info("code search index rebuilt: %d files in %.0fs", self.index.count(), time.monotonic() - started)
        except Exception:
            log.exception("rebuilding the code search index failed")
        finally:
            self.index_ready.set()

    # ------------------------------------------------------------ catalog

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
            # code is kept only for searchable primaries with code indexing on
            for k in keys:
                r = self.repo(k, user)
                if not (r["searchable"] and r["index_code"] and not r["same_as"]):
                    self._drop_code(k, user)
            self.conn.commit()
            self.version += 1
            self.catalog_version += 1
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

    def code_repos(self, connector: str, user: int = OWNER) -> list[dict]:
        """Repositories whose code this connector should fetch."""
        with self.lock:
            rows = self.conn.execute("SELECT * FROM repos WHERE user_id = ? AND connector = ? AND searchable = 1 AND "
                                     "index_code = 1 AND same_as = ''", (user, connector)).fetchall()
        out = []
        for d in map(self._row, rows):
            branch = d["branch"] or d["default_branch"]
            # a different branch than the one indexed means a full re-index
            commit = d["indexed_commit"] if d["indexed_branch"] == branch else ""
            out.append({"key": d["key"], "full_name": d["full_name"], "branch": branch, "indexed_commit": commit,
                        "external": d["external"], "web_url": d["web_url"]})
        return out

    def annotation(self, key: str, user: int = OWNER) -> dict | None:
        r = self.repo(key, user)
        if not r:
            return None
        primary = self.repo(r["same_as"], user) if r["same_as"] else None
        return {"searchable": r["searchable"] or bool(primary and primary["searchable"]), "label": r["label"],
                "full_name": r["full_name"], "aliases": r["aliases"], "project": r["project"],
                "version": r["version"], "status": r["status"], "description": r["description"],
                "same_as": primary["label"] if primary else ""}

    # ------------------------------------------------------------ code sync

    def begin(self, connector: str, key: str, commit: str, user: int = OWNER) -> str:
        r = self.repo(key, user)
        if not r or r["connector"] != connector:
            raise ValueError(f"unknown repository {key} for connector {connector}")
        sync = uuid.uuid4().hex
        self.syncs[sync] = {"user": user, "key": key, "commit": commit, "branch": r["branch"] or r["default_branch"],
                            "started": time.time(), "files": 0}
        return sync

    def add_files(self, sync: str, files: list[dict], user: int = OWNER) -> int:
        s = self.syncs.get(sync)
        if not s or s["user"] != user:
            raise ValueError("unknown or expired sync; start again")
        n, changed = 0, []
        with self.lock:
            for f in files:
                path, content = str(f.get("path") or ""), f.get("content")
                if not path or not isinstance(content, str) or len(content) > MAX_FILE_CHARS:
                    continue
                cur = self.conn.execute(
                    "INSERT INTO files (user_id, repo, path, language, size, content, sync) VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (user_id, repo, path) DO UPDATE SET language = excluded.language, size = excluded.size, "
                    "content = excluded.content, sync = excluded.sync WHERE files.content != excluded.content",
                    (user, s["key"], path[:1000], str(f.get("language") or "")[:40], len(content), content, sync))
                if cur.rowcount:  # new or changed: (re)indexed below
                    changed.append(path[:1000])
                # unchanged files: only mark them as seen in this sync (no reindexing)
                self.conn.execute("UPDATE files SET sync = ? WHERE user_id = ? AND repo = ? AND path = ? AND sync != ?",
                                  (sync, user, s["key"], path[:1000], sync))
                n += 1
            self.conn.commit()
            if changed and self.index is not None:
                marks = ",".join("?" * len(changed))
                self.index.put(self._files_for_index(f"WHERE user_id = ? AND repo = ? AND path IN ({marks})",
                                                     (user, s["key"], *changed)))
        s["files"] += n
        return n

    def end(self, sync: str, message: str = "", user: int = OWNER) -> dict:
        s = self.syncs.get(sync)
        if not s or s["user"] != user:
            raise ValueError("unknown or expired sync")
        del self.syncs[sync]
        with self.lock:
            gone = [r[0] for r in self.conn.execute("SELECT id FROM files WHERE user_id = ? AND repo = ? AND sync != ?",
                                                    (user, s["key"], sync))]
            removed = self.conn.execute("DELETE FROM files WHERE user_id = ? AND repo = ? AND sync != ?",
                                        (user, s["key"], sync)).rowcount
            if self.index is not None:
                self.index.delete(gone)
            files, size = self.conn.execute("SELECT count(*), coalesce(sum(size), 0) FROM files WHERE user_id = ? AND "
                                            "repo = ?", (user, s["key"])).fetchone()
            self.conn.execute("UPDATE repos SET indexed_commit = ?, indexed_branch = ?, indexed_at = ?, files = ?, "
                              "bytes = ?, code_message = ? WHERE user_id = ? AND key = ?",
                              (s["commit"], s["branch"], time.time(), files, size, message[:500], user, s["key"]))
            self.conn.commit()
            self.version += 1
        return {"files": files, "removed": removed}

    def code_problem(self, key: str, message: str, user: int = OWNER) -> None:
        with self.lock:
            self.conn.execute("UPDATE repos SET code_message = ? WHERE user_id = ? AND key = ?", (message[:500], user, key))
            self.conn.commit()

    def _drop_code(self, key: str, user: int) -> None:
        n = self.conn.execute("DELETE FROM files WHERE user_id = ? AND repo = ?", (user, key)).rowcount
        if n and self.index is not None:
            self.index.delete_repo(user, key)
        if n:
            self.conn.execute("UPDATE repos SET indexed_commit = '', files = 0, bytes = 0 WHERE user_id = ? AND key = ?",
                              (user, key))

    def publish(self, dest: Path) -> None:
        """A snapshot in the folder dest: code.db, and the search index (once it is built) in dest/index."""
        with self.lock:
            self.conn.commit()
            out = sqlite3.connect(dest / "code.db")
            self.conn.backup(out)
            out.execute("PRAGMA journal_mode = DELETE")
            out.close()
            if self.index is not None and self.index_ready.is_set():
                self.index.copy_to(dest / "index")
