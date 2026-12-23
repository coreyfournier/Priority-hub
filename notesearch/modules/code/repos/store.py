"""The code module's store in SQLite: each repository's files (in code.db, beside the core's repository list) and the
code search index (repos/index.py) kept in step as files arrive and go. It also writes the code-indexing columns of
the repos table (indexed_commit ... code_message), which are the code module's.

A code snapshot is a copy of code.db (a SQLite backup, which the search server opens read-only) and of the index."""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Protocol

from ....hub.repositories import RepositoryList
from ....persistence import sqlite_migrate as migrate
from ....users import OWNER

log = logging.getLogger("notesearch.hub")

MAX_FILE_CHARS = 1_000_000


class CodeRepository(Protocol):
    version: int  # code changed: publish a new code snapshot
    syncs: dict

    def code_repos(self, connector: str, user: int = OWNER) -> list[dict]: ...
    def begin(self, connector: str, key: str, commit: str, user: int = OWNER) -> str: ...
    def add_files(self, sync: str, files: list[dict], user: int = OWNER) -> int: ...
    def end(self, sync: str, message: str = "", user: int = OWNER) -> dict: ...
    def code_problem(self, key: str, message: str, user: int = OWNER) -> None: ...
    def publish(self, dest: Path) -> None: ...  # a folder: code.db and the search index


SCHEMA = """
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
    def __init__(self, repositories: RepositoryList, index=None):
        """repositories: the core's list (its file, code.db, holds the files too). index: the code search index to
        keep in step (a CodeIndexWriter, repos/index.py); None: no search."""
        self.repositories = repositories
        self.path = repositories.path
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA busy_timeout = 10000")  # the repository list writes the same file
        # each person's code is their own (two people may both have the same repository)
        migrate.add_users(self.conn, SCHEMA, ("files",))
        self._drop_fts()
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
            f"SELECT id, user_id AS user, repo, path, language, content FROM files {where}", args)]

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

    def _repos_changed(self, keys: list[str], user: int) -> None:
        """Code is kept only for searchable primaries with code indexing on."""
        with self.lock:
            for k in keys:
                r = self.repositories.repo(k, user)
                if r and not (r["searchable"] and r["index_code"] and not r["same_as"]):
                    self._drop_code(k, user)
            self.conn.commit()
            self.version += 1

    def code_repos(self, connector: str, user: int = OWNER) -> list[dict]:
        """Repositories whose code this connector should fetch."""
        out = []
        for d in self.repositories.repos(user):
            if d["connector"] != connector or not (d["searchable"] and d["index_code"] and not d["same_as"]):
                continue
            branch = d["branch"] or d["default_branch"]
            # a different branch than the one indexed means a full re-index
            commit = d["indexed_commit"] if d["indexed_branch"] == branch else ""
            out.append({"key": d["key"], "full_name": d["full_name"], "branch": branch, "indexed_commit": commit,
                        "external": d["external"], "web_url": d["web_url"]})
        return out

    # ------------------------------------------------------------ code sync

    def begin(self, connector: str, key: str, commit: str, user: int = OWNER) -> str:
        r = self.repositories.repo(key, user)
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
        """A snapshot in the folder dest: code.db (the repository list and the files), and the search index (once it
        is built) in dest/index."""
        with self.lock:
            self.conn.commit()
            out = sqlite3.connect(dest / "code.db")
            self.conn.backup(out)
            out.execute("PRAGMA journal_mode = DELETE")
            out.close()
            if self.index is not None and self.index_ready.is_set():
                self.index.copy_to(dest / "index")
