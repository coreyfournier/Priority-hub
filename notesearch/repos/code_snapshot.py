"""The hub's published code snapshot (code.db: the repository catalog and files with an FTS5 trigram index), read by
the search server's code search (codesearch.py). Read-only: opened with immutable=1, straight from the published
volume."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Protocol


class CodeSearchError(Exception):
    """The search couldn't run (for example, a malformed query)."""


class CodeSnapshotRepository(Protocol):
    def repos(self, user: int) -> list[dict]: ...  # by project, then name
    def search(self, user: int, terms: list[str], repos: list[str], path: str | None, language: str | None,
               limit: int) -> list[dict]: ...  # id, repo, path, language, content, score; best first
    def file(self, user: int, repo: str, path: str) -> dict | None: ...  # repo, path, language, content
    def close(self) -> None: ...


class SqliteCodeSnapshot:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self.conn.close()

    def repos(self, user: int) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM repos WHERE user_id = ? ORDER BY lower(project), "
                                                   "lower(full_name)", (user,))]

    def search(self, user: int, terms: list[str], repos: list[str], path: str | None, language: str | None,
               limit: int) -> list[dict]:
        """Files containing every term (each 3+ characters: the trigram index's minimum)."""
        match = " AND ".join('"' + t.replace('"', '""') + '"' for t in terms)
        sql = ("SELECT f.id, f.repo, f.path, f.language, f.content, bm25(files_fts, 8.0, 1.0) AS score FROM files_fts "
               "JOIN files f ON f.id = files_fts.rowid WHERE files_fts MATCH ? AND f.user_id = ?")
        args: list = [match, user]
        sql += f" AND f.repo IN ({','.join('?' * len(repos))})"
        args += repos
        if path:
            sql += " AND f.path LIKE ?"
            args.append("%" + path.strip().replace("*", "%") + "%")
        if language:
            sql += " AND lower(f.language) = lower(?)"
            args.append(language.strip())
        sql += " ORDER BY score LIMIT ?"
        args.append(limit)
        try:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]
        except sqlite3.OperationalError as e:
            raise CodeSearchError(str(e)) from e

    def file(self, user: int, repo: str, path: str) -> dict | None:
        r = self.conn.execute("SELECT repo, path, language, content FROM files WHERE user_id = ? AND repo = ? AND "
                              "path = ?", (user, repo, path)).fetchone()
        return dict(r) if r else None
