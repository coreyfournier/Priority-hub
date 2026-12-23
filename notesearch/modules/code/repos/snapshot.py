"""The hub's published code snapshot's code.db (the repository catalog and the files), read by the search server's code
search (modules/code/search.py), which finds files through the snapshot's search index (repos/index.py). Read-only:
opened with immutable=1, straight from the published volume."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Protocol


class CodeSnapshotRepository(Protocol):
    def repos(self, user: int) -> list[dict]: ...  # by project, then name
    def files_by_ids(self, user: int, ids: list[int]) -> dict[int, dict]: ...  # id -> repo, path, language, content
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

    def files_by_ids(self, user: int, ids: list[int]) -> dict[int, dict]:
        if not ids:
            return {}
        return {r["id"]: dict(r) for r in self.conn.execute(
            f"SELECT id, repo, path, language, content FROM files WHERE user_id = ? AND id IN ({','.join('?' * len(ids))})",
            (user, *ids))}

    def file(self, user: int, repo: str, path: str) -> dict | None:
        r = self.conn.execute("SELECT repo, path, language, content FROM files WHERE user_id = ? AND repo = ? AND "
                              "path = ?", (user, repo, path)).fetchone()
        return dict(r) if r else None
