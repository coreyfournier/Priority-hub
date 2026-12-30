"""Access tokens per person, and the change log.

1. The token store: permissions, only a hash kept, revoking and expiry, moving a .env token in, "last used" written at
   most once a minute, and a change log that can't be rewritten.
2. The hub: making and revoking tokens, a person's token sending items (and the token on the items), the token on
   each note version, and the log of who changed what.
3. The search/MCP server: a token's person and permissions, MCP_TOKEN moved into the hub, the web proxy's limits for
   tokens, and Claude's note tools needing Edit.
"""
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(tempfile.mkdtemp())
for n in ("notes", "data", "published", "local", "hub-pub", "enrich"):
    (ROOT / n).mkdir(parents=True)
os.environ.update(NOTES_DIR=str(ROOT / "notes"), DATA_DIR=str(ROOT / "data"), PUBLISHED_DIR=str(ROOT / "published"),
                  LOCAL_DIR=str(ROOT / "local"), HUB_DIR=str(ROOT / "hub-pub"), ENRICH_DIR=str(ROOT / "enrich"),
                  OWNER_NAMES="Jordan Lee", TZ="UTC", MCP_TOKEN="m" * 40, ADMIN_TOKEN="a" * 40,
                  NOTE_STATION_USERS="", HUB_URL="http://hub.test")

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from notesearch import server, users  # noqa: E402
from notesearch.hub import tokens as tk  # noqa: E402
from notesearch.hub.app import Publisher, build_app  # noqa: E402
from notesearch.hub.notes import NoteStore  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402

ADMIN = "a" * 40


def ok(cond, what):
    if not cond:
        print("FAILED:", what)
        sys.exit(1)
    print("ok:", what)


def refused(fn, *a, **kw):
    try:
        fn(*a, **kw)
        return False
    except (ValueError, sqlite3.DatabaseError, ToolError):
        return True


# ------------------------------------------------------------------ 1. the token store

db = HubDB(ROOT / "hub" / "hub.db")
db.conn.execute("INSERT INTO users (id, name, is_admin, created) VALUES (2, 'Sam', 0, ?)", (time.time(),))
db.conn.commit()
tokens = tk.Tokens(db)

t, secret = tokens.create(1, "Work PC collector", ["ingest"])
ok(secret.startswith("ph_") and len(secret) > 40 and t["id"].startswith("tk_"), "a token: ph_..., with an id tk_...")
raw = db.conn.execute("SELECT * FROM api_tokens WHERE id = ?", (t["id"],)).fetchone()
ok(raw["hash"] == tk.digest(secret) and secret not in json.dumps(dict(raw)), "only its hash is kept")
ok("token" not in t and t["permissions"] == ["ingest"] and t["status"] == "active", "details never carry the token")
ok(refused(tokens.create, 1, "x", ["write"]), "Edit without Read is refused")
ok(refused(tokens.create, 1, "x", ["delete"]), "an unknown permission is refused")
ok(refused(tokens.create, 1, "x", []), "no permissions is refused")
ok(refused(tokens.create, 1, "", ["read"]) and refused(tokens.create, 1, "x" * 61, ["read"]), "a name is needed, 60 at most")
ok(refused(tokens.create, 1, "x", ["read"], 7), "expiry is never, 30, 90 or 365 days")
c = tokens.check(secret)
ok(c == {"user": 1, "token_id": t["id"], "name": "Work PC collector", "permissions": ["ingest"]}, "a good token")
ok(tokens.check("ph_wrong") is None and tokens.check("") is None, "a wrong one isn't")
ok(tokens.get(1, t["id"])["last_used"], "using it sets 'last used'")
first = tokens.get(1, t["id"])["last_used"]
tokens.check(secret)
ok(tokens.get(1, t["id"])["last_used"] == first, "'last used' is written at most once a minute")

sam, sam_secret = tokens.create(2, "Sam's laptop", ["read", "write"], 30)
ok(tokens.check(sam_secret)["user"] == 2 and 29 * 86400 < sam["expires"] - time.time() <= 30 * 86400,
   "a token is its person's, and can expire")
ok([x["id"] for x in tokens.list(1)] == [t["id"]] and tokens.get(1, sam["id"]) is None,
   "each person sees only their own tokens")
ok(tokens.revoke(1, sam["id"]) is None and tokens.check(sam_secret), "nobody can revoke someone else's token")
ok(tokens.revoke(2, sam["id"])["status"] == "revoked" and tokens.check(sam_secret) is None, "revoked: no good")
ok(tokens.revoke(2, sam["id"]) is None, "revoking twice: nothing to revoke")
old, old_secret = tokens.create(1, "Old script", ["read"])
db.conn.execute("UPDATE api_tokens SET expires = ? WHERE id = ?", (time.time() - 1, old["id"]))
db.conn.commit()
ok(tokens.check(old_secret) is None and tokens.get(1, old["id"])["status"] == "expired", "expired: no good")

env_hash = tk.digest("m" * 40)
moved = tokens.import_hash(1, "Claude (MCP_TOKEN from .env)", env_hash, ["read", "write"], "env:MCP_TOKEN")
ok(moved["source"] == "env:MCP_TOKEN" and tokens.check("m" * 40)["token_id"] == moved["id"], "a .env token moves in")
ok(tokens.import_hash(1, "again", env_hash, ["read"], "env:MCP_TOKEN")["id"] == moved["id"],
   "moving it in again changes nothing")
tokens.revoke(1, moved["id"])
ok(tokens.import_hash(1, "again", env_hash, ["read", "write"], "env:MCP_TOKEN")["status"] == "revoked",
   "and never brings back a revoked one")
ok(refused(tokens.import_hash, 1, "x", "not-a-hash", ["read"], "env"), "a hash must be a sha256")

tokens.log(1, t["id"], "ingest", "items.upsert", "teams", "3 added")
ok(refused(db.conn.execute, "UPDATE changes SET action = 'x'"), "the change log can't be edited")
ok(refused(db.conn.execute, "DELETE FROM changes"), "or deleted from")
db.conn.rollback()

# ------------------------------------------------------------------ 2. the hub

store = NoteStore(ROOT / "notes-hub", ZoneInfo("UTC"))
pub = Publisher(db, store, ROOT / "hub-pub")
hub = build_app(db, store, pub, ADMIN, "i" * 40)
client = TestClient(hub)
me = {"Authorization": f"Bearer {ADMIN}", "X-User-Id": "1"}

r = client.post("/tokens", headers=me, json={"name": "Teams agent", "permissions": ["ingest", "read"],
                                             "expires_days": 90})
ok(r.status_code == 201 and r.json()["token"].startswith("ph_"), "POST /tokens shows the token once")
agent_secret, agent_id = r.json()["token"], r.json()["id"]
listed = client.get("/tokens", headers=me).json()
ok(all("token" not in x and "hash" not in x for x in listed["tokens"]) and "write" in listed["permissions"],
   "GET /tokens never shows a token or its hash")
ok(client.post("/tokens", headers=me, json={"name": "x", "permissions": ["write"]}).status_code == 400,
   "the hub refuses Edit without Read")

ok(client.put("/admin/connectors/teams", headers=me, json={"type": "push"}).status_code == 200, "a push source")
item = {"id": "m1", "kind": "chat", "title": "Standup", "body": "hello", "occurred": "2026-12-09T10:00:00Z"}
r = client.post("/ingest/v1/items", headers={"Authorization": f"Bearer {agent_secret}"},
                json={"connector": "teams", "items": [item]})
ok(r.status_code == 200 and r.json()["added"] == 1, f"a person's token with Send items can send: {r.text[:200]}")
ok(db.conn.execute("SELECT token_id FROM items WHERE external_id = 'm1'").fetchone()[0] == agent_id,
   "the item says which token sent it")
log = client.get(f"/tokens/{agent_id}/changes", headers=me).json()["changes"]
ok(log and log[0]["action"] == "items.upsert" and log[0]["via"] == "ingest" and log[0]["target"] == "teams",
   "and the change log has it under the token")
_, read_only = tokens.create(1, "Reader", ["read"])
ok(client.post("/ingest/v1/items", headers={"Authorization": f"Bearer {read_only}"},
               json={"connector": "teams", "items": [item]}).status_code == 401, "a token without Send items can't")
r = client.post("/ingest/v1/items", headers={"Authorization": "Bearer " + "i" * 40},
                json={"connector": "teams", "items": [{**item, "body": "changed"}]})
ok(r.status_code == 200 and db.conn.execute("SELECT token_id FROM items WHERE external_id = 'm1'").fetchone()[0] == "",
   "INGEST_TOKEN (.env) still works, and its items say no token")
client.post(f"/tokens/{agent_id}/revoke", headers=me)
ok(client.post("/ingest/v1/items", headers={"Authorization": f"Bearer {agent_secret}"},
               json={"connector": "teams", "items": [item]}).status_code == 401, "a revoked token can't send")

client.patch("/admin/settings", headers=me, json={"mcp_write_notes": True})
r = client.post("/notes", headers={**me, "X-Written-By": "claude", "X-Via": "mcp", "X-Token-Id": "tk_0123456789ab"},
                json={"title": "From an agent", "body": "one\n"})
nid = r.json()["id"]
ok(r.status_code == 201 and r.json()["edited_token"] == "tk_0123456789ab", "a note says which token made it")
client.put(f"/notes/{nid}", headers={**me, "X-Via": "web"}, json={"body": "two\n"})
hist = client.get(f"/notes/{nid}/history", headers=me).json()["versions"]
ok(hist[0]["token"] == "tk_0123456789ab" and hist[0]["by"] == "claude", "its history keeps the token per version")
ok(store.get(nid)["edited_token"] == "", "a change from the web page clears it")
everything = client.get("/changes", headers=me).json()["changes"]
ok([c["action"] for c in everything][:2] == ["note.update", "note.create"] and everything[0]["via"] == "web"
   and everything[1]["token_id"] == "tk_0123456789ab", "the change log: what, how and with which token")
ok(client.get("/changes", headers={**me, "X-User-Id": "2"}).json()["changes"] == [],
   "each person sees only their own changes")
ok(client.get("/tokens/tk_ffffffffffff/changes", headers=me).status_code == 404, "an unknown token's changes: 404")
r = client.post("/tokens/check", headers=me, json={"token": read_only})
ok(r.status_code == 200 and r.json()["permissions"] == ["read"], "the server can check a token")
ok(client.post("/tokens/check", headers=me, json={"token": agent_secret}).status_code == 404, "a revoked one: 404")
ok(client.post("/tokens/check", json={"token": read_only}).status_code == 401, "checking needs ADMIN_TOKEN")

# ------------------------------------------------------------------ 3. the search/MCP server


async def echo(scope, receive, send):
    body = json.dumps({"user": scope.get(users.SCOPE_KEY), "token": scope.get(users.TOKEN_KEY)}).encode()
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": body})


known = {"ph_reader": {"user": 2, "token_id": "tk_aaaaaaaaaaaa", "name": "Sam's reader", "permissions": ["read"]},
         "ph_sender": {"user": 2, "token_id": "tk_bbbbbbbbbbbb", "name": "Sender", "permissions": ["ingest"]}}


async def fake_check(token):
    return known.get(token)


auth = server.Auth(echo, "m" * 40, web_open=False, admin_token=ADMIN, check=fake_check)
web = TestClient(auth)
r = web.get("/api/v1/x", headers={"Authorization": "Bearer ph_reader"}).json()
ok(r["user"] == 2 and r["token"]["token_id"] == "tk_aaaaaaaaaaaa", "a person's token: their requests, traced to it")
ok(web.post("/mcp", headers={"Authorization": "Bearer ph_reader"}).status_code == 200, "Read opens /mcp")
r = web.post("/mcp", headers={"Authorization": "Bearer ph_sender"})
ok(r.status_code == 403 and "Read" in r.json()["error"], "a token without Read can't search or read")
ok(web.get("/api/v1/x", headers={"Authorization": "Bearer ph_nope"}).status_code == 401, "an unknown token can't")
r = web.post("/mcp", headers={"Authorization": "Bearer " + "m" * 40}).json()
ok(r["user"] == 1 and r["token"]["name"] == "MCP_TOKEN (.env)", "until the hub has it, MCP_TOKEN works from .env")
auth.env_imported = True
ok(web.post("/mcp", headers={"Authorization": "Bearer " + "m" * 40}).status_code == 401,
   "once moved into the hub, only the hub decides (here it doesn't know it)")
known["m" * 40] = {"user": 1, "token_id": "tk_cccccccccccc", "name": "Claude (MCP_TOKEN from .env)",
                   "permissions": ["read", "write"]}
ok(web.post("/mcp", headers={"Authorization": "Bearer " + "m" * 40}).json()["token"]["token_id"] == "tk_cccccccccccc",
   "and its changes are traced to the hub's token for it")

# moving MCP_TOKEN in: through the real hub
import httpx  # noqa: E402

real_post = httpx.post
httpx.post = lambda url, **kw: client.post(url.replace("http://hub.test", ""), json=kw["json"], headers=kw["headers"])
try:
    db.conn.execute("DELETE FROM api_tokens WHERE source = 'env:MCP_TOKEN'")
    db.conn.commit()
    fresh = server.Auth(echo, "m" * 40, web_open=False, admin_token=ADMIN)
    fresh.import_env_token("http://hub.test", ADMIN, "m" * 40, tries=1)
finally:
    httpx.post = real_post
row = db.conn.execute("SELECT * FROM api_tokens WHERE source = 'env:MCP_TOKEN'").fetchone()
ok(fresh.env_imported and row and row["hash"] == tk.digest("m" * 40) and row["permissions"] == "read,write",
   "MCP_TOKEN is moved into the hub by its hash, as the owner's Read and Edit token")


# a token's limits through the web proxy (refused before anything is forwarded)
def proxied(method, path, token):
    scope = {"type": "http", "method": method, "path": f"/api/v1/hub/{path}", "headers": [], "query_string": b"",
             "path_params": {"path": path}, users.SCOPE_KEY: 2, users.TOKEN_KEY: token}
    from starlette.requests import Request

    from notesearch import web as web_mod

    async def body():
        return {"type": "http.request", "body": b"{}"}
    req = Request(scope, body)
    return asyncio.run(web_mod._forward(req, "HUB_URL", web_mod.HUB_ALLOWED, "hub")).status_code


reader, editor = known["ph_reader"], {**known["ph_reader"], "permissions": ["read", "write"]}
ok(proxied("POST", "tokens", editor) == 403, "a token can't make tokens through the web proxy")
ok(proxied("GET", "changes", editor) == 403 and proxied("PATCH", "admin/settings", editor) == 403,
   "or read the log, or change settings")
ok(proxied("POST", "notes", reader) == 403, "a Read-only token can't change notes through it")
ok(proxied("POST", "notes", editor) != 403, "an Edit token can (it goes on to the hub)")

# Claude's note tools: Edit needed, and the token goes with the change
client.patch("/admin/settings", headers=me, json={"mcp_write_notes": True})


class Hub:
    def __init__(self, url):
        pass

    def __enter__(self):
        return client

    def __exit__(self, *exc):
        return False


server._hub_client = Hub


def ctx(user, token):
    return SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={users.SCOPE_KEY: user, users.TOKEN_KEY: token})))


try:
    server.create_note("Nope", ctx=ctx(1, {"token_id": "tk_aaaaaaaaaaaa", "name": "Reader", "permissions": ["read"]}))
    ok(False, "a Read-only token can't create notes")
except ToolError as e:
    ok("may only read" in str(e), "a Read-only token can't create notes, and is told how to allow it")
out = server.create_note("Agent note", "x\n", ctx=ctx(1, {"token_id": "tk_dddddddddddd", "name": "Editor",
                                                          "permissions": ["read", "write"]}))
new_id = out.split("note_id hub:")[1].split(",")[0]
ok(store.get(new_id)["edited_token"] == "tk_dddddddddddd", "an Edit token's note is traced to it")
last = client.get("/changes", headers=me).json()["changes"][0]
ok(last["action"] == "note.create" and last["via"] == "mcp" and last["token_id"] == "tk_dddddddddddd",
   "and logged as made through MCP with that token")
print("all good")
