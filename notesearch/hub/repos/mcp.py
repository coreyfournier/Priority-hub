"""Each person's MCP connections: the servers whose tools Ask may use (hub/mcp_client.py). The key for a server is in
the vault (mcp/<id>), never here."""
from __future__ import annotations

import json
from typing import Protocol

from ...persistence.sqlite import SqliteDatabase

JSON_FIELDS = {"tools": "[]", "allowed": "[]"}
FIELDS = {"name", "url", "header", "transport", "enabled", "tools", "allowed", "refreshed", "error"}


class McpConnectionRepository(Protocol):
    def list(self, user: int) -> list[dict]: ...
    def get(self, user: int, conn_id: str) -> dict | None: ...
    def add(self, user: int, conn: dict) -> None: ...  # id, name, url, header, transport, created
    def update(self, user: int, conn_id: str, fields: dict) -> None: ...
    def delete(self, user: int, conn_id: str) -> None: ...
    def count(self, user: int) -> int: ...


SCHEMA = """
CREATE TABLE IF NOT EXISTS mcp_connections (
    user_id   INTEGER NOT NULL,
    id        TEXT NOT NULL,
    name      TEXT NOT NULL,                 -- short, used in tool names: <name>__<tool>
    url       TEXT NOT NULL,
    header    TEXT NOT NULL DEFAULT 'Authorization',  -- the header the key goes in
    transport TEXT NOT NULL DEFAULT 'http',  -- http (streamable HTTP) or sse
    enabled   INTEGER NOT NULL DEFAULT 1,
    tools     TEXT NOT NULL DEFAULT '[]',    -- what the server offered when last read: [{name, description, schema, read_only}]
    allowed   TEXT NOT NULL DEFAULT '[]',    -- the tools the person lets Ask use
    refreshed REAL,
    error     TEXT NOT NULL DEFAULT '',
    created   REAL NOT NULL,
    PRIMARY KEY (user_id, id)
);
"""


class SqliteMcpConnections:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        db.script(SCHEMA)

    @staticmethod
    def _out(r: dict | None) -> dict | None:
        if r is None:
            return None
        r.pop("user_id", None)
        for k, empty in JSON_FIELDS.items():
            r[k] = json.loads(r.get(k) or empty)
        r["enabled"] = bool(r["enabled"])
        return r

    def list(self, user: int) -> list[dict]:
        return [self._out(r) for r in self.db.rows("SELECT * FROM mcp_connections WHERE user_id = ? ORDER BY created",
                                                   (user,))]

    def get(self, user: int, conn_id: str) -> dict | None:
        return self._out(self.db.row("SELECT * FROM mcp_connections WHERE user_id = ? AND id = ?", (user, conn_id)))

    def add(self, user: int, conn: dict) -> None:
        self.db.run("INSERT INTO mcp_connections (user_id, id, name, url, header, transport, created) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (user, conn["id"], conn["name"], conn["url"], conn["header"], conn["transport"], conn["created"]))

    def update(self, user: int, conn_id: str, fields: dict) -> None:
        bad = set(fields) - FIELDS
        if bad:
            raise ValueError(f"not a connection field: {sorted(bad)}")
        values = {k: json.dumps(v) if k in JSON_FIELDS else int(v) if k == "enabled" else v for k, v in fields.items()}
        if values:
            self.db.run(f"UPDATE mcp_connections SET {', '.join(f'{k} = ?' for k in values)} "
                        "WHERE user_id = ? AND id = ?", (*values.values(), user, conn_id))

    def delete(self, user: int, conn_id: str) -> None:
        self.db.run("DELETE FROM mcp_connections WHERE user_id = ? AND id = ?", (user, conn_id))

    def count(self, user: int) -> int:
        return self.db.value("SELECT count(*) FROM mcp_connections WHERE user_id = ?", (user,), 0)
