"""The hub's published code snapshot's code.db (the repository catalog and the files), read by the search server's code
search (modules/code/search.py), which finds files through the snapshot's search index (repos/index.py). Read-only:
opened with immutable=1, straight from the published volume."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Protocol


class CodeSnapshotRepository(Protocol):
    def repos(self, orgs: list[int]) -> list[dict]: ...  # these organizations', by project, then name
    def files_by_ids(self, orgs: list[int], ids: list[int]) -> dict[int, dict]: ...  # id -> org_id, repo, path, ...
    def file(self, org: int, repo: str, path: str) -> dict | None: ...  # org_id, repo, path, language, content
    def close(self) -> None: ...


class SqliteCodeSnapshot:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self.conn.close()

    def repos(self, orgs: list[int]) -> list[dict]:
        if not orgs:
            return []
        return [dict(r) for r in self.conn.execute(
            f"SELECT * FROM repos WHERE org_id IN ({','.join('?' * len(orgs))}) ORDER BY lower(project), "
            "lower(full_name), org_id", tuple(orgs))]

    def files_by_ids(self, orgs: list[int], ids: list[int]) -> dict[int, dict]:
        if not ids or not orgs:
            return {}
        return {r["id"]: dict(r) for r in self.conn.execute(
            f"SELECT id, org_id, repo, path, language, content FROM files WHERE org_id IN ({','.join('?' * len(orgs))}) "
            f"AND id IN ({','.join('?' * len(ids))})", (*orgs, *ids))}

    def file(self, org: int, repo: str, path: str) -> dict | None:
        r = self.conn.execute("SELECT org_id, repo, path, language, content FROM files WHERE org_id = ? AND repo = ? "
                              "AND path = ?", (org, repo, path)).fetchone()
        return dict(r) if r else None
