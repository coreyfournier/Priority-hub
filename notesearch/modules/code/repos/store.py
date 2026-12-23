"""The code module's store in SQLite (code.db): each organization's repositories' files, the code indexing state of
each repository (code_state), and the code search index (repos/index.py) kept in step as files arrive and go.

A code snapshot is a copy of code.db (a SQLite backup, which the search server opens read-only) with the repository
list added (repos: the core's list with each repository's indexing state), and a copy of the index.

Before organizations, files belonged to a person (user_id) and the repository list lived here; on start-up the files
go to the organization made from that person's data (the owner's: organization 1) and the indexing state moves to
code_state, once the core has copied the list to hub.db."""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Protocol

from ....hub.repositories import RepositoryList

log = logging.getLogger("notesearch.hub")

MAX_FILE_CHARS = 1_000_000
STATE = ("indexed_commit", "indexed_branch", "indexed_at", "files", "bytes", "code_message")


class CodeRepository(Protocol):
    version: int  # code changed: publish a new code snapshot
    syncs: dict

    def code_repos(self, org: int, connector: str, connector_user: int) -> list[dict]: ...
    def state(self, org: int) -> dict[str, dict]: ...  # repository key -> indexing state
    def begin(self, org: int, connector: str, key: str, commit: str, user: int) -> str: ...
    def add_files(self, sync: str, files: list[dict], user: int) -> int: ...
    def end(self, sync: str, message: str, user: int) -> dict: ...
    def code_problem(self, org: int, key: str, message: str) -> None: ...
    def publish(self, dest: Path) -> None: ...  # a folder: code.db (with the repository list) and the search index


SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id       INTEGER PRIMARY KEY,
    org_id   INTEGER NOT NULL,
    repo     TEXT NOT NULL,
    path     TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT '',
    size     INTEGER NOT NULL,
    content  TEXT NOT NULL,
    sync     TEXT NOT NULL DEFAULT '',
    UNIQUE (org_id, repo, path)
);
CREATE TABLE IF NOT EXISTS code_state (
    org_id         INTEGER NOT NULL,
    repo           TEXT NOT NULL,
    indexed_commit TEXT NOT NULL DEFAULT '',
    indexed_branch TEXT NOT NULL DEFAULT '',
    indexed_at     REAL,
    files          INTEGER NOT NULL DEFAULT 0,
    bytes          INTEGER NOT NULL DEFAULT 0,
    code_message   TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (org_id, repo)
);
"""
SNAPSHOT_REPOS = """
CREATE TABLE repos (
    org_id INTEGER NOT NULL, key TEXT NOT NULL, host TEXT, full_name TEXT, name TEXT, web_url TEXT,
    default_branch TEXT, archived INTEGER, source_description TEXT, searchable INTEGER, index_code INTEGER,
    aliases TEXT, description TEXT, project TEXT, version TEXT, status TEXT, same_as TEXT, branch TEXT,
    indexed_commit TEXT, indexed_branch TEXT, indexed_at REAL, files INTEGER, bytes INTEGER, code_message TEXT,
    PRIMARY KEY (org_id, key)
);
"""
SNAPSHOT_COLS = ("key", "host", "full_name", "name", "web_url", "default_branch", "archived", "source_description",
                 "searchable", "index_code", "aliases", "description", "project", "version", "status", "same_as",
                 "branch")


class SqliteCodeStore:
    def __init__(self, path: Path, repositories: RepositoryList, index=None,
                 org_of_legacy_user: Callable[[int], int] | None = None):
        """repositories: the core's list. index: the code search index to keep in step (a CodeIndexWriter,
        repos/index.py); None: no search. org_of_legacy_user: where a person's files from before organizations go."""
        path.parent.mkdir(parents=True, exist_ok=True)
        self.repositories = repositories
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self._drop_fts()
        self._from_users(org_of_legacy_user or (lambda u: u))
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self.lock = threading.RLock()
        self.version = 0
        self.syncs: dict[str, dict] = {}
        self.index = index
        self.index_ready = threading.Event()
        repositories.on_change(self._repos_changed)
        if index is not None:
            threading.Thread(target=self._check_index, name="code-index", daemon=True).start()
        else:
            self.index_ready.set()

    def _columns(self, table: str) -> list[str]:
        return [r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")]

    def _from_users(self, org_of: Callable[[int], int]) -> None:
        """code.db from before organizations: files by person become files by organization, and the repository
        list's indexing state becomes code_state (the list itself was copied to hub.db by the core)."""
        if "user_id" in self._columns("files"):
            users = [r[0] for r in self.conn.execute("SELECT DISTINCT user_id FROM files")]
            log.info("code.db: files now belong to organizations")
            self.conn.execute("ALTER TABLE files RENAME COLUMN user_id TO org_id")
            # largest id first, so a person's new organization number never meets another's rows still to move
            for u in sorted(users, reverse=True):
                if org_of(u) != u:
                    self.conn.execute("UPDATE files SET org_id = ? WHERE org_id = ?", (org_of(u), u))
            self.conn.commit()
        if "user_id" in self._columns("repos"):
            self.conn.executescript(SCHEMA)
            for r in self.conn.execute("SELECT * FROM repos").fetchall():
                self.conn.execute(f"INSERT OR REPLACE INTO code_state (org_id, repo, {', '.join(STATE)}) VALUES "
                                  f"(?, ?, {', '.join('?' * len(STATE))})",
                                  (org_of(r["user_id"]), r["key"], *[r[c] for c in STATE]))
            self.conn.execute("DROP TABLE repos")
            self.conn.commit()
            log.info("code.db: the repository list is in hub.db now; indexing state kept in code_state")

    def _drop_fts(self) -> None:
        """code.db from before the search index moved out: its SQLite full-text table goes (and the space with it)."""
        if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'files_fts'").fetchone():
            log.info("code.db: dropping the old full-text table (code search has its own index now)")
            for trigger in ("files_ai", "files_ad", "files_au"):
                self.conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            self.conn.execute("DROP TABLE files_fts")
            self.conn.commit()
            self.conn.execute("VACUUM")

    def file_count(self) -> int:
        with self.lock:
            return self.conn.execute("SELECT count(*) FROM files").fetchone()[0]

    # ------------------------------------------------------------ the search index

    def _files_for_index(self, where: str = "", args=()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            f"SELECT id, org_id AS org, repo, path, language, content FROM files {where}", args)]

    def _check_index(self) -> None:
        """Rebuild the search index from code.db when it was never built (or built differently), or when it holds a
        different number of files (a restart in the middle of a sync)."""
        from .index import INDEX_VERSION
        try:
            files = self.file_count()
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

    # ------------------------------------------------------------ which code to keep

    def _repos_changed(self, org: int, keys: list[str]) -> None:
        """Code is kept only for searchable primaries with code indexing on."""
        with self.lock:
            for k in keys:
                r = self.repositories.repo(k, org)
                if r and not (r["searchable"] and r["index_code"] and not r["same_as"]):
                    self._drop_code(org, k)
            self.conn.commit()
            self.version += 1

    def state(self, org: int) -> dict[str, dict]:
        with self.lock:
            return {r["repo"]: dict(r) for r in self.conn.execute("SELECT * FROM code_state WHERE org_id = ?", (org,))}

    def code_repos(self, org: int, connector: str, connector_user: int) -> list[dict]:
        """Repositories whose code this connector should fetch."""
        state = self.state(org)
        out = []
        for d in self.repositories.repos(org):
            if (d["connector"], d["connector_user"]) != (connector, connector_user):
                continue
            if not (d["searchable"] and d["index_code"] and not d["same_as"]):
                continue
            branch = d["branch"] or d["default_branch"]
            s = state.get(d["key"], {})
            # a different branch than the one indexed means a full re-index
            commit = s.get("indexed_commit", "") if s.get("indexed_branch") == branch else ""
            out.append({"key": d["key"], "full_name": d["full_name"], "branch": branch, "indexed_commit": commit,
                        "external": d["external"], "web_url": d["web_url"]})
        return out

    # ------------------------------------------------------------ code sync

    def begin(self, org: int, connector: str, key: str, commit: str, user: int) -> str:
        r = self.repositories.repo(key, org)
        if not r or (r["connector"], r["connector_user"]) != (connector, user):
            raise ValueError(f"unknown repository {key} for connector {connector}")
        sync = uuid.uuid4().hex
        self.syncs[sync] = {"user": user, "org": org, "key": key, "commit": commit,
                            "branch": r["branch"] or r["default_branch"], "started": time.time(), "files": 0}
        return sync

    def add_files(self, sync: str, files: list[dict], user: int) -> int:
        s = self.syncs.get(sync)
        if not s or s["user"] != user:
            raise ValueError("unknown or expired sync; start again")
        n, changed, org = 0, [], s["org"]
        with self.lock:
            for f in files:
                path, content = str(f.get("path") or ""), f.get("content")
                if not path or not isinstance(content, str) or len(content) > MAX_FILE_CHARS:
                    continue
                cur = self.conn.execute(
                    "INSERT INTO files (org_id, repo, path, language, size, content, sync) VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (org_id, repo, path) DO UPDATE SET language = excluded.language, size = excluded.size, "
                    "content = excluded.content, sync = excluded.sync WHERE files.content != excluded.content",
                    (org, s["key"], path[:1000], str(f.get("language") or "")[:40], len(content), content, sync))
                if cur.rowcount:  # new or changed: (re)indexed below
                    changed.append(path[:1000])
                # unchanged files: only mark them as seen in this sync (no reindexing)
                self.conn.execute("UPDATE files SET sync = ? WHERE org_id = ? AND repo = ? AND path = ? AND sync != ?",
                                  (sync, org, s["key"], path[:1000], sync))
                n += 1
            self.conn.commit()
            if changed and self.index is not None:
                marks = ",".join("?" * len(changed))
                self.index.put(self._files_for_index(f"WHERE org_id = ? AND repo = ? AND path IN ({marks})",
                                                     (org, s["key"], *changed)))
        s["files"] += n
        return n

    def end(self, sync: str, message: str, user: int) -> dict:
        s = self.syncs.get(sync)
        if not s or s["user"] != user:
            raise ValueError("unknown or expired sync")
        del self.syncs[sync]
        org = s["org"]
        with self.lock:
            gone = [r[0] for r in self.conn.execute("SELECT id FROM files WHERE org_id = ? AND repo = ? AND sync != ?",
                                                    (org, s["key"], sync))]
            removed = self.conn.execute("DELETE FROM files WHERE org_id = ? AND repo = ? AND sync != ?",
                                        (org, s["key"], sync)).rowcount
            if self.index is not None:
                self.index.delete(gone)
            files, size = self.conn.execute("SELECT count(*), coalesce(sum(size), 0) FROM files WHERE org_id = ? AND "
                                            "repo = ?", (org, s["key"])).fetchone()
            self.conn.execute(
                "INSERT INTO code_state (org_id, repo, indexed_commit, indexed_branch, indexed_at, files, bytes, "
                "code_message) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (org_id, repo) DO UPDATE SET "
                "indexed_commit = excluded.indexed_commit, indexed_branch = excluded.indexed_branch, "
                "indexed_at = excluded.indexed_at, files = excluded.files, bytes = excluded.bytes, "
                "code_message = excluded.code_message",
                (org, s["key"], s["commit"], s["branch"], time.time(), files, size, message[:500]))
            self.conn.commit()
            self.version += 1
        return {"files": files, "removed": removed}

    def code_problem(self, org: int, key: str, message: str) -> None:
        with self.lock:
            self.conn.execute("INSERT INTO code_state (org_id, repo, code_message) VALUES (?, ?, ?) "
                              "ON CONFLICT (org_id, repo) DO UPDATE SET code_message = excluded.code_message",
                              (org, key, message[:500]))
            self.conn.commit()
            self.version += 1

    def _drop_code(self, org: int, key: str) -> None:
        n = self.conn.execute("DELETE FROM files WHERE org_id = ? AND repo = ?", (org, key)).rowcount
        if n and self.index is not None:
            self.index.delete_repo(org, key)
        if n:
            self.conn.execute("UPDATE code_state SET indexed_commit = '', files = 0, bytes = 0 WHERE org_id = ? AND "
                              "repo = ?", (org, key))

    def publish(self, dest: Path) -> None:
        """A snapshot in the folder dest: code.db with the repository list added, and the search index (once it is
        built) in dest/index."""
        listed = self.repositories.all_repos()
        with self.lock:
            self.conn.commit()
            out = sqlite3.connect(dest / "code.db")
            self.conn.backup(out)
            states = {(r["org_id"], r["repo"]): dict(r) for r in self.conn.execute("SELECT * FROM code_state")}
            out.executescript(SNAPSHOT_REPOS)
            for r in listed:
                st = states.get((r["org"], r["key"]), {})
                values = [json.dumps(r[c]) if c == "aliases" else r[c] for c in SNAPSHOT_COLS]
                out.execute(f"INSERT INTO repos (org_id, {', '.join(SNAPSHOT_COLS)}, {', '.join(STATE)}) VALUES "
                            f"({', '.join('?' * (1 + len(SNAPSHOT_COLS) + len(STATE)))})",
                            (r["org"], *values, st.get("indexed_commit", ""), st.get("indexed_branch", ""),
                             st.get("indexed_at"), st.get("files", 0), st.get("bytes", 0), st.get("code_message", "")))
            out.commit()
            out.execute("PRAGMA journal_mode = DELETE")
            out.close()
            if self.index is not None and self.index_ready.is_set():
                self.index.copy_to(dest / "index")
