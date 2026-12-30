"""The catalog module's store in SQLite (catalog.db), written by the hub: each organization's catalog.

- projects: one per crawled project, with the commit and the SHA-256 of the enriched document last ingested
- nodes: one per thing (service, table, field, endpoint, event, topic, consumer, ...), per project; a transport's
  shared view across projects has project ''
- edges: the relationships, each with how it is known (resolution, confidence, evidence); indexed both ways, so a
  traversal is one recursive query
- areas: ownership areas per project; changes: one per stored delta (kept when a project goes)
- search: full-text over each node's summary and names (FTS5), and over changes

A snapshot is a SQLite backup of the whole file, which the search server opens read-only."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Protocol


class CatalogRepository(Protocol):
    version: int

    def project_state(self, org: int) -> dict[str, dict]: ...  # name -> commit, sha256, schema_version
    def has_change(self, org: int, key: str) -> bool: ...
    def replace_project(self, org: int, row: dict, sha256: str, nodes: list, edges: list, areas: list) -> None: ...
    def add_change(self, org: int, change: dict) -> None: ...
    def remove_projects(self, org: int, names: list[str]) -> int: ...
    def transport_inputs(self, org: int) -> tuple[list[dict], list[dict], dict]: ...
    def replace_transports(self, org: int, nodes: list[dict]) -> None: ...
    def counts(self, org: int) -> dict: ...
    def publish(self, dest: Path, settings: dict) -> None: ...  # with the settings the search server needs


SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    org_id INTEGER NOT NULL, name TEXT NOT NULL, provider TEXT NOT NULL DEFAULT '', remote_url TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '', commit_id TEXT NOT NULL DEFAULT '', commit_date TEXT NOT NULL DEFAULT '',
    crawled_at TEXT NOT NULL DEFAULT '', schema_version TEXT NOT NULL DEFAULT '', sha256 TEXT NOT NULL DEFAULT '',
    web_url_template TEXT NOT NULL DEFAULT '', errors INTEGER NOT NULL DEFAULT 0, ingested_at REAL NOT NULL,
    PRIMARY KEY (org_id, name)
);
CREATE TABLE IF NOT EXISTS nodes (
    org_id INTEGER NOT NULL, project TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '', attrs TEXT NOT NULL DEFAULT '{}', source_file TEXT, source_line INTEGER,
    url TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (org_id, project, id)
);
CREATE INDEX IF NOT EXISTS nodes_id ON nodes (org_id, id);
CREATE INDEX IF NOT EXISTS nodes_kind ON nodes (org_id, kind, name);
CREATE TABLE IF NOT EXISTS edges (
    org_id INTEGER NOT NULL, project TEXT NOT NULL, type TEXT NOT NULL, from_id TEXT NOT NULL, to_id TEXT NOT NULL,
    discriminator TEXT NOT NULL DEFAULT '', resolution TEXT NOT NULL, confidence REAL, evidence TEXT NOT NULL DEFAULT '',
    environment TEXT NOT NULL DEFAULT '', props TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (org_id, project, type, from_id, to_id, discriminator)
);
CREATE INDEX IF NOT EXISTS edges_from ON edges (org_id, from_id, type);
CREATE INDEX IF NOT EXISTS edges_to ON edges (org_id, to_id, type);
CREATE TABLE IF NOT EXISTS areas (
    org_id INTEGER NOT NULL, project TEXT NOT NULL, path TEXT NOT NULL, kind TEXT NOT NULL DEFAULT '',
    commits INTEGER NOT NULL DEFAULT 0, confidence TEXT NOT NULL DEFAULT '', top_team TEXT NOT NULL DEFAULT '',
    codeowners TEXT NOT NULL DEFAULT '[]', candidates TEXT NOT NULL DEFAULT '[]', evidence TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (org_id, project, path)
);
CREATE TABLE IF NOT EXISTS changes (
    org_id INTEGER NOT NULL, key TEXT NOT NULL, project TEXT NOT NULL, from_commit TEXT NOT NULL DEFAULT '',
    to_commit TEXT NOT NULL DEFAULT '', date TEXT NOT NULL DEFAULT '', kinds TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '', body TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (org_id, key)
);
CREATE INDEX IF NOT EXISTS changes_project ON changes (org_id, project, date);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(
    org_id UNINDEXED, project UNINDEXED, id UNINDEXED, kind UNINDEXED, name, text, tokenize = 'unicode61'
);
"""
SEARCHED = ("service", "table", "field", "endpoint", "event", "topic", "queue", "consumer", "entry", "cosmos",
            "azure", "dependency", "datastore", "setting", "rollup")


def _text(n: dict) -> str:
    """What full-text search matches: the summary plus the identifiers people type."""
    a = n.get("attrs") or {}
    extra = [n["id"], n.get("description") or "", n.get("source_file") or "", a.get("route") or "",
             a.get("operationId") or "", a.get("clrNamespace") or "", a.get("purpose") or "", a.get("method") or ""]
    extra += [f.get("name", "") for f in a.get("fields") or []]
    extra += [s.get("name", "") for s in a.get("subscriptions") or []]
    return " ".join([n.get("summary") or ""] + [x for x in extra if x])


class SqliteCatalogStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self.lock = threading.RLock()
        self.version = 0

    def project_state(self, org: int) -> dict[str, dict]:
        with self.lock:
            return {r["name"]: {"commit": r["commit_id"], "sha256": r["sha256"], "schema_version": r["schema_version"]}
                    for r in self.conn.execute("SELECT name, commit_id, sha256, schema_version FROM projects "
                                               "WHERE org_id = ?", (org,))}

    def has_change(self, org: int, key: str) -> bool:
        with self.lock:
            return self.conn.execute("SELECT 1 FROM changes WHERE org_id = ? AND key = ?", (org, key)).fetchone() is not None

    def _delete_project(self, c, org: int, name: str) -> None:
        c.execute("DELETE FROM search WHERE org_id = ? AND project = ?", (org, name))
        for table in ("nodes", "edges", "areas"):
            c.execute(f"DELETE FROM {table} WHERE org_id = ? AND project = ?", (org, name))
        c.execute("DELETE FROM projects WHERE org_id = ? AND name = ?", (org, name))

    def _put_nodes(self, c, org: int, nodes: list[dict]) -> None:
        for n in nodes:
            c.execute("INSERT OR REPLACE INTO nodes (org_id, project, id, kind, name, description, attrs, source_file, "
                      "source_line, url, summary) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (org, n["project"], n["id"], n["kind"], n["name"] or n["id"], n.get("description") or "",
                       json.dumps(n.get("attrs") or {}), n.get("source_file"), n.get("source_line"), n.get("url") or "",
                       n.get("summary") or ""))
            if n["kind"] in SEARCHED and not (n["kind"] in ("topic", "queue") and n["project"]):
                c.execute("INSERT INTO search (org_id, project, id, kind, name, text) VALUES (?, ?, ?, ?, ?, ?)",
                          (org, n["project"], n["id"], n["kind"], n["name"] or n["id"], _text(n)))

    def replace_project(self, org: int, row: dict, sha256: str, nodes: list, edges: list, areas: list) -> None:
        """A project's rows, all at once (its old ones go: a node or edge gone from the crawl goes here too)."""
        import time
        with self.lock, self.conn:
            c = self.conn
            self._delete_project(c, org, row["name"])
            c.execute("INSERT INTO projects (org_id, name, provider, remote_url, branch, commit_id, commit_date, "
                      "crawled_at, schema_version, sha256, web_url_template, errors, ingested_at) VALUES "
                      "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (org, row["name"], row["provider"], row["remote_url"], row["branch"], row["commit"],
                       row["commit_date"], row["crawled_at"], row["schema_version"], sha256, row["web_url_template"],
                       row["errors"], time.time()))
            self._put_nodes(c, org, nodes)
            for e in edges:
                c.execute("INSERT OR REPLACE INTO edges (org_id, project, type, from_id, to_id, discriminator, "
                          "resolution, confidence, evidence, environment, props) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                          (org, row["name"], e["type"], e["from_id"], e["to_id"], e["discriminator"], e["resolution"],
                           e["confidence"], e["evidence"], e["environment"], json.dumps(e["props"])))
            for a in areas:
                c.execute("INSERT OR REPLACE INTO areas (org_id, project, path, kind, commits, confidence, top_team, "
                          "codeowners, candidates, evidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                          (org, row["name"], a["path"], a["kind"], a["commits"], a["confidence"], a["top_team"],
                           json.dumps(a["codeowners"]), json.dumps(a["candidates"]), json.dumps(a["evidence"])))
        self.version += 1

    def add_change(self, org: int, change: dict) -> None:
        with self.lock, self.conn:
            self.conn.execute("INSERT OR IGNORE INTO changes (org_id, key, project, from_commit, to_commit, date, kinds, "
                              "summary, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                              (org, change["key"], change["project"], change["from_commit"], change["to_commit"],
                               change["date"], json.dumps(change["kinds"]), change["summary"], change["body"]))
            self.conn.execute("INSERT INTO search (org_id, project, id, kind, name, text) VALUES (?, ?, ?, 'change', ?, ?)",
                              (org, change["project"], f"change:{change['key']}", f"{change['project']} change",
                               change["summary"] + " " + change["body"]))
        self.version += 1

    def remove_projects(self, org: int, names: list[str]) -> int:
        """Projects no longer in the manifest: their nodes, edges and areas go; their changes stay."""
        with self.lock, self.conn:
            for name in names:
                self._delete_project(self.conn, org, name)
        if names:
            self.version += 1
        return len(names)

    def transport_inputs(self, org: int) -> tuple[list[dict], list[dict], dict]:
        """Every project's transport declarations, every edge touching a transport or setting a label, and event
        names."""
        with self.lock:
            declared = [self._node(r) for r in self.conn.execute(
                "SELECT * FROM nodes WHERE org_id = ? AND kind IN ('topic', 'queue') AND project != ''", (org,))]
            edges = [self._edge(r) for r in self.conn.execute(
                "SELECT * FROM edges WHERE org_id = ? AND (to_id LIKE 'topic:%' OR to_id LIKE 'queue:%' "
                "OR from_id LIKE 'topic:%' OR from_id LIKE 'queue:%' OR type = 'SETS_LABEL')", (org,))]
            events = {r["id"]: r["name"] for r in self.conn.execute(
                "SELECT id, name FROM nodes WHERE org_id = ? AND kind = 'event'", (org,))}
        return declared, edges, events

    def replace_transports(self, org: int, nodes: list[dict]) -> None:
        with self.lock, self.conn:
            c = self.conn
            c.execute("DELETE FROM search WHERE org_id = ? AND project = '' AND kind IN ('topic', 'queue')", (org,))
            c.execute("DELETE FROM nodes WHERE org_id = ? AND project = '' AND kind IN ('topic', 'queue')", (org,))
            self._put_nodes(c, org, nodes)
        self.version += 1

    @staticmethod
    def _node(r) -> dict:
        d = dict(r)
        d.pop("org_id", None)
        d["attrs"] = json.loads(d["attrs"] or "{}")
        return d

    @staticmethod
    def _edge(r) -> dict:
        d = dict(r)
        d.pop("org_id", None)
        d["props"] = json.loads(d["props"] or "{}")
        return d

    def counts(self, org: int) -> dict:
        with self.lock:
            q = lambda sql: self.conn.execute(sql, (org,)).fetchone()[0]
            return {"projects": q("SELECT count(*) FROM projects WHERE org_id = ?"),
                    "nodes": q("SELECT count(*) FROM nodes WHERE org_id = ?"),
                    "edges": q("SELECT count(*) FROM edges WHERE org_id = ?"),
                    "changes": q("SELECT count(*) FROM changes WHERE org_id = ?")}

    def publish(self, dest: Path, settings: dict) -> None:
        with self.lock:
            self.conn.commit()
            out = sqlite3.connect(dest / "catalog.db")
            self.conn.backup(out)
            out.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            out.executemany("INSERT INTO settings (key, value) VALUES (?, ?)",
                            [(k, json.dumps(v)) for k, v in settings.items()])
            out.commit()
            out.execute("PRAGMA journal_mode = DELETE")
            out.close()
