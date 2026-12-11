"""The enrichment snapshot (annotations.db): finished enrichment results, the embedding vectors, which enrichers are on,
and the models and endpoints that made them. The enricher writes one per change (enrich/worker.py); the indexer reads
the current one (indexer.py). A snapshot is a SQLite file by design: written once, then only read, by a service that
has no network."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Protocol

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE annotations (enricher TEXT, key TEXT, text TEXT, data TEXT, model_id INTEGER,
                          endpoint_id INTEGER, PRIMARY KEY (enricher, key));
CREATE TABLE models (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE endpoints (id INTEGER PRIMARY KEY, name TEXT, local INTEGER);
CREATE TABLE vectors (key TEXT PRIMARY KEY, model TEXT, vector BLOB);
"""


class EnrichSnapshotWriter(Protocol):
    def set_enabled(self, enrichers: list[str]) -> None: ...
    def add_models(self, rows) -> None: ...  # (id, name)
    def add_endpoints(self, rows) -> None: ...  # (id, name, local)
    def add_annotations(self, rows) -> None: ...  # (enricher, key, text, data JSON, model id, endpoint id)
    def add_vectors(self, rows) -> None: ...  # (key, model, vector bytes)
    def close(self) -> None: ...


class SqliteEnrichSnapshotWriter:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(path)
        self.conn.executescript(SCHEMA)

    def set_enabled(self, enrichers: list[str]) -> None:
        self.conn.execute("INSERT INTO meta VALUES ('enabled', ?)", (json.dumps(enrichers),))

    def add_models(self, rows) -> None:
        self.conn.executemany("INSERT INTO models VALUES (?, ?)", rows)

    def add_endpoints(self, rows) -> None:
        self.conn.executemany("INSERT INTO endpoints VALUES (?, ?, ?)", rows)

    def add_annotations(self, rows) -> None:
        self.conn.executemany("INSERT INTO annotations VALUES (?, ?, ?, ?, ?, ?)", rows)

    def add_vectors(self, rows) -> None:
        self.conn.executemany("INSERT INTO vectors VALUES (?, ?, ?)", rows)

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()


class SnapshotError(Exception):
    """The snapshot couldn't be read."""


def read(path: Path) -> dict:
    """Everything in a snapshot: annotations [(enricher, key, text, data, model id, endpoint id)], models [(id, name)],
    endpoints [(id, name, local)], vectors [(key, model, vector)], enabled {enricher}. Older snapshots don't record
    who made a result (model and endpoint ids are None, no models or endpoints)."""
    try:
        src = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True)
        try:
            cols = {r[1] for r in src.execute("PRAGMA table_info(annotations)")}
            stamped = "endpoint_id" in cols
            made_by = "model_id, endpoint_id" if stamped else "NULL, NULL"
            out = {
                "annotations": src.execute(f"SELECT enricher, key, text, data, {made_by} FROM annotations").fetchall(),
                "models": src.execute("SELECT id, name FROM models").fetchall() if stamped else [],
                "endpoints": src.execute("SELECT id, name, local FROM endpoints").fetchall() if stamped else [],
                "vectors": src.execute("SELECT key, model, vector FROM vectors").fetchall(),
            }
            row = src.execute("SELECT value FROM meta WHERE key = 'enabled'").fetchone()
            out["enabled"] = set(json.loads(row[0])) if row else set()
            return out
        finally:
            src.close()
    except sqlite3.Error as e:
        raise SnapshotError(str(e)) from e
