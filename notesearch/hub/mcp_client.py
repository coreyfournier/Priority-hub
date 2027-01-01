"""MCP connections: each person adds the MCP servers whose tools Ask may use.

A connection is a server's address, how to reach it (streamable HTTP, or SSE for older servers) and optionally a key
sent in a header (kept in the vault as mcp/<id>, never shown again). When a connection is added or refreshed the hub
reads the server's tools; the person ticks which ones Ask may use. A tool the server marks read-only runs when Ask
calls it; any other tool waits for the person to approve that call on the Ask page.

Only remote servers: nothing is started on the hub. Addresses on the hub's own machine and its services are refused.
What a tool returns is someone else's text: Ask is told to treat it as data, not instructions.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.parse
import uuid

from ..users import OWNER

NAME = re.compile(r"[a-z][a-z0-9_]{0,23}")
HEADER = re.compile(r"[A-Za-z][A-Za-z0-9\-]{0,39}")
TRANSPORTS = ("http", "sse")
MAX_RESULT = 20_000
# the hub's own machine and the services beside it: a connection must not point at them
BLOCKED_HOSTS = {"localhost", "notesearch-mcp", "notesearch-enricher", "notesearch-hub", "notesearch-ui",
                 "notesearch-signin", "ollama", "host.docker.internal"}


class McpError(RuntimeError):
    """The server couldn't be reached, refused the key, or the tool failed."""


def check_url(url: str) -> str:
    url = str(url or "").strip()
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("the address must start with http:// or https://")
    host = p.hostname.lower()
    if host in BLOCKED_HOSTS or host.startswith(("127.", "0.")) or host in ("::1", "[::1]") or host.endswith(".localhost"):
        raise ValueError("that address is the hub's own machine or one of its services")
    if p.username or p.password:
        raise ValueError("put the key in the key field, not in the address")
    if len(url) > 500:
        raise ValueError("the address is too long")
    return url


def describe_args(schema: dict) -> str:
    props = (schema or {}).get("properties") or {}
    required = set((schema or {}).get("required") or [])
    parts = []
    for name, spec in list(props.items())[:15]:
        spec = spec if isinstance(spec, dict) else {}
        kind = spec.get("type") or ("one of " + "/".join(map(str, spec["enum"][:6])) if spec.get("enum") else "value")
        parts.append(f"{name} ({kind}{', required' if name in required else ''})")
    return ", ".join(parts) or "none"


def _text(result) -> str:
    out = []
    for c in getattr(result, "content", None) or []:
        kind = getattr(c, "type", "")
        if kind == "text":
            out.append(getattr(c, "text", ""))
        elif kind == "resource":
            res = getattr(c, "resource", None)
            out.append(getattr(res, "text", "") or f"[resource {getattr(res, 'uri', '')}]")
        else:
            out.append(f"[{kind or 'content'} not shown]")
    if not "".join(out).strip() and getattr(result, "structured_content", None) is not None:
        out.append(json.dumps(result.structured_content, ensure_ascii=False)[:MAX_RESULT])
    return "\n".join(out).strip()


class Transport:
    """Talks MCP to one server. A separate class so tests can put a fake in its place."""

    async def _session(self, url, headers, transport, timeout, fn):
        import httpx2
        from mcp import Client
        from mcp.client.sse import sse_client
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client
        if transport == "sse":
            async with Client(sse_client(url, headers=headers, timeout=15, sse_read_timeout=timeout),
                              read_timeout_seconds=timeout, cache=None) as c:
                return await fn(c)
        async with create_mcp_http_client(headers=headers, timeout=httpx2.Timeout(15, read=timeout)) as http:
            async with Client(streamable_http_client(url, http_client=http), read_timeout_seconds=timeout,
                              cache=None) as c:
                return await fn(c)

    def list_tools(self, url: str, headers: dict, transport: str, timeout: float) -> list[dict]:
        async def go(c):
            tools, cursor = [], None
            for _ in range(10):
                r = await c.list_tools(cursor=cursor) if cursor else await c.list_tools()
                tools += r.tools
                cursor = r.next_cursor
                if not cursor:
                    break
            return tools
        found = asyncio.run(asyncio.wait_for(self._session(url, headers, transport, timeout, go), timeout + 15))
        out = []
        for t in found[:200]:
            ann = getattr(t, "annotations", None)
            out.append({"name": t.name[:64], "description": (t.description or getattr(t, "title", "") or "")[:500],
                        "schema": t.input_schema if isinstance(t.input_schema, dict) else {},
                        "read_only": bool(ann and getattr(ann, "read_only_hint", False))})
        return out

    def call(self, url: str, headers: dict, transport: str, tool: str, args: dict, timeout: float) -> tuple[str, bool]:
        async def go(c):
            return await c.call_tool(tool, args)
        result = asyncio.run(asyncio.wait_for(self._session(url, headers, transport, timeout, go), timeout + 15))
        return _text(result), bool(getattr(result, "is_error", False))


class McpConnections:
    """One person's connections (the "mcp_connections" repository and the vault)."""

    def __init__(self, db, settings_fn, user: int = OWNER, transport: Transport | None = None, now=time.time):
        self.db, self.settings_fn, self.user, self.now = db, settings_fn, user, now
        self.repo = db.repo("mcp_connections")
        self.transport = transport or Transport()

    # ------------------------------------------------------------ the person's list

    def _secret_name(self, conn_id: str) -> str:
        return f"mcp/{conn_id}"

    def _view(self, c: dict) -> dict:
        has_key = self._secret_name(c["id"]) in self.db.secrets.names(self.user, "mcp/")
        return {**{k: c[k] for k in ("id", "name", "url", "header", "transport", "enabled", "allowed", "refreshed",
                                     "error", "created")},
                "tools": [{k: t.get(k) for k in ("name", "description", "read_only")} for t in c["tools"]],
                "has_key": has_key}

    def list(self) -> list[dict]:
        return [self._view(c) for c in self.repo.list(self.user)]

    def _get(self, conn_id: str) -> dict:
        c = self.repo.get(self.user, conn_id)
        if not c:
            raise ValueError("no such connection")
        return c

    def add(self, name: str, url: str, header: str = "Authorization", key: str = "", transport: str = "http") -> dict:
        limit = int(self.settings_fn().get("mcp_max_connections", 10))
        if self.repo.count(self.user) >= limit:
            raise ValueError(f"you have {limit} connections, the most allowed (Settings › Ask tools)")
        name = str(name or "").strip().lower()
        if not NAME.fullmatch(name):
            raise ValueError("the name is a short word: lowercase letters, digits and _ (up to 24), starting with a letter")
        if any(c["name"] == name for c in self.repo.list(self.user)):
            raise ValueError(f"you already have a connection named {name}")
        header = str(header or "Authorization").strip()
        if not HEADER.fullmatch(header):
            raise ValueError("the header is a name such as Authorization or X-API-Key")
        if transport not in TRANSPORTS:
            raise ValueError("transport must be http or sse")
        conn_id = uuid.uuid4().hex[:12]
        self.repo.add(self.user, {"id": conn_id, "name": name, "url": check_url(url), "header": header,
                                  "transport": transport, "created": self.now()})
        if key:
            try:
                self.db.secrets.put(self.user, self._secret_name(conn_id), str(key))
            except ValueError:
                self.repo.delete(self.user, conn_id)
                raise
        return self.refresh(conn_id)

    def update(self, conn_id: str, changes: dict) -> dict:
        c = self._get(conn_id)
        fields = {}
        if "enabled" in changes:
            if not isinstance(changes["enabled"], bool):
                raise ValueError("enabled must be true or false")
            fields["enabled"] = changes["enabled"]
        if "allowed" in changes:
            names = {t["name"] for t in c["tools"]}
            allowed = changes["allowed"]
            if not isinstance(allowed, list) or not all(isinstance(a, str) and a in names for a in allowed):
                raise ValueError("allowed lists tools the server offers")
            fields["allowed"] = sorted(set(allowed))
        if "url" in changes:
            fields["url"] = check_url(changes["url"])
        if "header" in changes:
            if not HEADER.fullmatch(str(changes["header"] or "")):
                raise ValueError("the header is a name such as Authorization or X-API-Key")
            fields["header"] = changes["header"]
        if "transport" in changes:
            if changes["transport"] not in TRANSPORTS:
                raise ValueError("transport must be http or sse")
            fields["transport"] = changes["transport"]
        if changes.get("key"):
            self.db.secrets.put(self.user, self._secret_name(conn_id), str(changes["key"]))
        elif changes.get("clear_key"):
            self.db.secrets.delete(self.user, self._secret_name(conn_id))
        self.repo.update(self.user, conn_id, fields)
        if {"url", "header", "transport", "key", "clear_key"} & set(changes):
            return self.refresh(conn_id)
        return self._view(self._get(conn_id))

    def delete(self, conn_id: str) -> None:
        self._get(conn_id)
        self.repo.delete(self.user, conn_id)
        self.db.secrets.delete(self.user, self._secret_name(conn_id))

    def _headers(self, c: dict) -> dict:
        key = self.db.secrets.get_or_none(self.user, self._secret_name(c["id"]))
        if not key:
            return {}
        if c["header"].lower() == "authorization" and not re.match(r"(?i)(bearer|basic|token) ", key):
            key = f"Bearer {key}"
        return {c["header"]: key}

    def refresh(self, conn_id: str) -> dict:
        """Reads the server's tools again. Tools no longer offered leave the allowed list; when a connection is read
        for the first time, its read-only tools start allowed."""
        c = self._get(conn_id)
        timeout = int(self.settings_fn().get("mcp_call_timeout", 60))
        try:
            tools = self.transport.list_tools(c["url"], self._headers(c), c["transport"], timeout)
        except Exception as e:  # unreachable, refused the key, not an MCP server
            msg = f"{type(e).__name__}: {e}"[:300] if str(e) else type(e).__name__
            self.repo.update(self.user, conn_id, {"error": msg, "refreshed": self.now()})
            return self._view(self._get(conn_id))
        names = {t["name"] for t in tools}
        first = c["refreshed"] is None
        allowed = [t["name"] for t in tools if t["read_only"]] if first else [a for a in c["allowed"] if a in names]
        self.repo.update(self.user, conn_id, {"tools": tools, "allowed": allowed, "error": "", "refreshed": self.now()})
        return self._view(self._get(conn_id))

    # ------------------------------------------------------------ for Ask

    def ask_tools(self) -> dict:
        """{tool name for Ask ("<connection>__<tool>"): {"description", "read_only", "conn_id", "tool"}}: the allowed
        tools of the enabled connections, up to mcp_max_tools."""
        limit = int(self.settings_fn().get("mcp_max_tools", 20))
        out = {}
        for c in self.repo.list(self.user):
            if not c["enabled"] or c["error"]:
                continue
            for t in c["tools"]:
                if t["name"] not in c["allowed"] or len(out) >= limit:
                    continue
                desc = re.sub(r"\s+", " ", t.get("description") or "").strip()[:300]
                out[f"{c['name']}__{t['name']}"] = {
                    "description": f"[{c['name']}, an MCP server you connected{'' if t['read_only'] else '; changes something: the user approves each call'}] "
                                   f"{desc} args: {describe_args(t.get('schema') or {})}",
                    "read_only": bool(t["read_only"]), "conn_id": c["id"], "tool": t["name"], "conn": c["name"]}
        return out

    def call(self, conn_id: str, tool: str, args: dict) -> str:
        c = self._get(conn_id)
        if not c["enabled"]:
            raise McpError(f"the connection {c['name']} is turned off")
        if tool not in c["allowed"]:
            raise McpError(f"{tool} isn't allowed on {c['name']} (Settings › Ask tools)")
        timeout = int(self.settings_fn().get("mcp_call_timeout", 60))
        try:
            text, is_error = self.transport.call(c["url"], self._headers(c), c["transport"], tool, args, timeout)
        except Exception as e:
            raise McpError(f"{c['name']}: {type(e).__name__}: {str(e)[:300]}") from e
        if is_error:
            raise McpError(f"{c['name']} said: {text[:500]}")
        return text[:MAX_RESULT]
