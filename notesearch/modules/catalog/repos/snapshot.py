"""The published catalog snapshot (catalog.db), read by the search server's catalog queries (modules/catalog/query.py).
Read-only: opened with immutable=1, straight from the published volume."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Protocol


class CatalogSnapshotRepository(Protocol):
    def search(self, orgs: list[int], match: str, kinds: list[str], projects: list[str], limit: int) -> list[dict]: ...
    def nodes(self, orgs: list[int], ids: list[str]) -> list[dict]: ...
    def edges(self, orgs: list[int], ids: list[str], direction: str, types: list[str] | None = None) -> list[dict]: ...
    def project_nodes(self, orgs: list[int], project: str, kinds: list[str]) -> list[dict]: ...
    def areas(self, orgs: list[int], project: str) -> list[dict]: ...
    def projects(self, orgs: list[int]) -> list[dict]: ...
    def kind_counts(self, orgs: list[int]) -> list[dict]: ...  # (org, project, kind, n)
    def changes(self, orgs: list[int], projects: list[str], since: str, limit: int) -> list[dict]: ...
    def settings(self) -> dict: ...
    def close(self) -> None: ...


def _marks(n: int) -> str:
    return ",".join("?" * n)


class SqliteCatalogSnapshot:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self.conn.close()

    @staticmethod
    def _node(r) -> dict:
        d = dict(r)
        d["org"] = d.pop("org_id")
        d["attrs"] = json.loads(d["attrs"] or "{}")
        return d

    @staticmethod
    def _edge(r) -> dict:
        d = dict(r)
        d["org"] = d.pop("org_id")
        d["props"] = json.loads(d["props"] or "{}")
        return d

    def search(self, orgs, match, kinds, projects, limit) -> list[dict]:
        """Nodes whose text matches (FTS5), best first, as (org, project, id, kind, rank)."""
        if not orgs:
            return []
        sql = (f"SELECT org_id, project, id, kind, bm25(search, 4.0, 1.0) AS rank FROM search WHERE search MATCH ? "
               f"AND org_id IN ({_marks(len(orgs))})")
        args = [match, *orgs]
        if kinds:
            sql += f" AND kind IN ({_marks(len(kinds))})"
            args += kinds
        if projects:
            sql += f" AND (project IN ({_marks(len(projects))}) OR project = '')"
            args += projects
        sql += " ORDER BY rank LIMIT ?"
        args.append(limit)
        try:
            return [dict(r) for r in self.conn.execute(sql, args)]
        except sqlite3.OperationalError as e:  # a query FTS5 can't parse
            raise ValueError(str(e)) from None

    def nodes(self, orgs, ids) -> list[dict]:
        if not orgs or not ids:
            return []
        return [self._node(r) for r in self.conn.execute(
            f"SELECT * FROM nodes WHERE org_id IN ({_marks(len(orgs))}) AND id IN ({_marks(len(ids))}) "
            "ORDER BY project != '', project", (*orgs, *ids))]

    def edges(self, orgs, ids, direction, types=None) -> list[dict]:
        """Edges leaving (direction "out") or reaching ("in") any of ids."""
        if not orgs or not ids:
            return []
        col = "from_id" if direction == "out" else "to_id"
        sql = f"SELECT * FROM edges WHERE org_id IN ({_marks(len(orgs))}) AND {col} IN ({_marks(len(ids))})"
        args = [*orgs, *ids]
        if types:
            sql += f" AND type IN ({_marks(len(types))})"
            args += types
        return [self._edge(r) for r in self.conn.execute(sql, args)]

    def project_nodes(self, orgs, project, kinds) -> list[dict]:
        if not orgs:
            return []
        return [self._node(r) for r in self.conn.execute(
            f"SELECT * FROM nodes WHERE org_id IN ({_marks(len(orgs))}) AND project = ? AND kind IN ({_marks(len(kinds))})",
            (*orgs, project, *kinds))]

    def areas(self, orgs, project) -> list[dict]:
        if not orgs:
            return []
        out = []
        for r in self.conn.execute(f"SELECT * FROM areas WHERE org_id IN ({_marks(len(orgs))}) AND project = ?",
                                   (*orgs, project)):
            d = dict(r)
            for k in ("codeowners", "candidates", "evidence"):
                d[k] = json.loads(d[k] or "[]")
            out.append(d)
        return out

    def projects(self, orgs) -> list[dict]:
        if not orgs:
            return []
        return [dict(r) for r in self.conn.execute(
            f"SELECT * FROM projects WHERE org_id IN ({_marks(len(orgs))}) ORDER BY name", tuple(orgs))]

    def kind_counts(self, orgs) -> list[dict]:
        if not orgs:
            return []
        return [dict(r) for r in self.conn.execute(
            f"SELECT org_id AS org, project, kind, count(*) AS n FROM nodes WHERE org_id IN ({_marks(len(orgs))}) "
            "GROUP BY org_id, project, kind", tuple(orgs))]

    def changes(self, orgs, projects, since, limit) -> list[dict]:
        if not orgs:
            return []
        sql = f"SELECT * FROM changes WHERE org_id IN ({_marks(len(orgs))}) AND date >= ?"
        args = [*orgs, since or ""]
        if projects:
            sql += f" AND project IN ({_marks(len(projects))})"
            args += projects
        sql += " ORDER BY date DESC LIMIT ?"
        args.append(limit)
        out = []
        for r in self.conn.execute(sql, args):
            d = dict(r)
            d["org"] = d.pop("org_id")
            d["kinds"] = json.loads(d["kinds"] or "[]")
            out.append(d)
        return out

    def settings(self) -> dict:
        try:
            return {r["key"]: json.loads(r["value"]) for r in self.conn.execute("SELECT key, value FROM settings")}
        except sqlite3.OperationalError:  # a snapshot from before settings were published with it
            return {}
