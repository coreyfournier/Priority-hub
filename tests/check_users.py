"""More than one user: every person sees only their own data.

1. A hub.db from before users is converted on start-up: every row is the owner's (user 1), shared settings move to
   user 0, and nothing is lost (including columns added after a table's first version).
2. The hub keeps two people apart: connectors with the same name, items with the same source id, reviews, questions,
   Focus state and notes, settings. A shared setting can't be changed by someone who isn't an admin.
3. The published sources snapshot carries each document's owner.
4. The search index: Note Station items go to the user their account is given (NOTE_STATION_USERS), hub documents
   to their owner, and search, notes, to-dos, people and notebooks return only the asker's.
5. The server's auth: X-User-Id counts only with ADMIN_TOKEN; the MCP token and the open web UI are the owner's.
"""
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
notes, data, published, local, hub_out = (ROOT / n for n in ("notes", "data", "published", "local", "hub-pub"))
for p in (notes, data, published, local, hub_out):
    p.mkdir(parents=True)
os.environ.update(NOTES_DIR=str(notes), DATA_DIR=str(data), PUBLISHED_DIR=str(published), LOCAL_DIR=str(local),
                  HUB_DIR=str(hub_out), ENRICH_DIR=str(ROOT / "enrich"), OWNER_NAMES="Jordan Lee",
                  TZ="Europe/London", MCP_TOKEN="m" * 40, ADMIN_TOKEN="a" * 40,
                  NOTE_STATION_USERS="1000001=1,1000002=2", VAULT_KEY_FILE=str(ROOT / "vault.key"))
(ROOT / "vault.key").write_text("AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=\n")  # a test key: connector tokens go in the vault

from starlette.testclient import TestClient  # noqa: E402

from notesearch import users  # noqa: E402
from notesearch.persistence import sqlite_migrate as migrate  # noqa: E402
from notesearch.hub.app import Publisher, build_app  # noqa: E402
from notesearch.hub.ask import Ask  # noqa: E402
from notesearch.hub.repositories import open_repositories  # noqa: E402
from notesearch import modules  # noqa: E402
from notesearch.hub.app import start_modules  # noqa: E402
from notesearch.hub.notes import NoteStore  # noqa: E402
from notesearch.hub.priority import Priorities  # noqa: E402
from notesearch.hub.review import Reviews  # noqa: E402
from notesearch.hub.store import HubDB, clean_item  # noqa: E402

ADMIN = "a" * 40


def ok(cond, what):
    if not cond:
        print("FAILED:", what)
        sys.exit(1)
    print("ok:", what)


# ------------------------------------------------------------------ 1. converting a database from before users

old = ROOT / "old" / "hub.db"
old.parent.mkdir()
c = sqlite3.connect(old)
c.executescript("""
CREATE TABLE items (item_id TEXT PRIMARY KEY, connector TEXT NOT NULL, kind TEXT NOT NULL, external_id TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '', body TEXT NOT NULL DEFAULT '', format TEXT NOT NULL DEFAULT 'text',
  url TEXT NOT NULL DEFAULT '', container TEXT NOT NULL DEFAULT '', people TEXT NOT NULL DEFAULT '[]',
  occurred REAL NOT NULL, modified REAL NOT NULL, metadata TEXT NOT NULL DEFAULT '{}', hash TEXT NOT NULL,
  received REAL NOT NULL);
CREATE INDEX items_connector ON items (connector, occurred);
CREATE TABLE connectors (name TEXT PRIMARY KEY, type TEXT NOT NULL, runs_on TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1, interval_minutes INTEGER NOT NULL DEFAULT 15, settings TEXT NOT NULL DEFAULT '{}',
  secrets TEXT NOT NULL DEFAULT '{}', created REAL NOT NULL);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE reviews (id TEXT PRIMARY KEY, pr_url TEXT NOT NULL, host TEXT NOT NULL DEFAULT '',
  repo_key TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, step TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '', focus TEXT NOT NULL DEFAULT '', pr TEXT NOT NULL DEFAULT '{}',
  context TEXT NOT NULL DEFAULT '[]', result TEXT NOT NULL DEFAULT '{}', posted TEXT NOT NULL DEFAULT '[]',
  created REAL NOT NULL, finished REAL, watch INTEGER NOT NULL DEFAULT 0);
CREATE TABLE priority_state (key TEXT PRIMARY KEY, override_score REAL, band TEXT, pinned INTEGER NOT NULL DEFAULT 0,
  snoozed_until REAL, done INTEGER NOT NULL DEFAULT 0, done_at REAL, note TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '', updated REAL NOT NULL);
CREATE TABLE priority_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',
  text TEXT NOT NULL, created REAL NOT NULL);
""")
c.execute("INSERT INTO items VALUES ('gh:abc', 'gh', 'email', 'x1', 'Old mail', 'body', 'text', '', '', '[]', 1, 1, "
          "'{}', 'h', 1)")
c.execute("INSERT INTO connectors VALUES ('gh', 'github', 'nas', 1, 15, '{}', '{\"token\": \"t\"}', 1)")
c.execute("INSERT INTO settings VALUES ('review_model', '\"model-x\"')")
c.execute("INSERT INTO settings VALUES ('vip_people', '[\"Sam Rivera\"]')")
c.execute("INSERT INTO reviews (id, pr_url, status, created, watch) VALUES ('aaaaaaaaaaaa', 'https://github.com/o/r/pull/1', "
          "'done', 1, 1)")
c.execute("INSERT INTO priority_state (key, done, title, updated) VALUES ('todo:1', 1, 'Old done item', 1)")
c.execute("INSERT INTO priority_notes (key, title, text, created) VALUES ('todo:1', 'Old done item', 'did it', 1)")
c.commit()
c.close()

odb = HubDB(old)
Reviews(odb, None, lambda: odb.settings(1), lambda: [], "", "", "", "")
Priorities(odb, lambda: odb.settings(1), "", "", "", "", [])
ok(odb.users() == [{"id": 1, "name": "", "admin": True, "sign_in": ""}], "the owner exists as user 1, an admin")
ok(odb.recent_items(None, 10, user=1)[0]["title"] == "Old mail" and odb.recent_items(None, 10, user=2) == [],
   "old items are the owner's")
ok(odb.connectors(1)[0]["name"] == "gh" and odb.connectors_with_secrets(1)[0]["secrets"] == {"token": "t"},
   "old connectors (with their secrets) are the owner's")
ok(odb.settings(1)["review_model"] == "model-x" and odb.settings(1)["vip_people"] == ["Sam Rivera"],
   "old settings kept")
row = odb.conn.execute("SELECT user_id FROM settings WHERE key = 'review_model'").fetchone()
ok(row[0] == users.SYSTEM, "a shared setting moved to user 0")
r = odb.conn.execute("SELECT user_id, watch FROM reviews").fetchone()
ok(tuple(r) == (1, 1), "old reviews are the owner's, with columns added later (watch) kept")
ok(odb.conn.execute("SELECT user_id, title FROM priority_state").fetchone()[1] == "Old done item"
   and odb.conn.execute("SELECT user_id FROM priority_notes").fetchone()[0] == 1, "old Focus state and notes kept")
ok(not migrate.needs_users(odb.conn, ("items", "connectors", "settings", "reviews", "priority_state")),
   "every table converted")
ok({r[1] for r in odb.conn.execute("PRAGMA index_list(items)")} >= {"items_connector"}, "indexes rebuilt")
HubDB(old)  # opening it again changes nothing
ok(len(odb.recent_items(None, 10, user=1)) == 1, "a second start-up converts nothing again")

# ------------------------------------------------------------------ 2. two people in one hub

db = HubDB(ROOT / "hub" / "hub.db")
db.conn.execute("INSERT INTO users (id, name, is_admin, created) VALUES (2, 'Priya', 0, ?)", (time.time(),))
db.conn.commit()
repos = open_repositories(db)
services = {}


def svc(user):
    if user not in services:
        st = lambda: db.settings(user)
        n = NoteStore(ROOT / "hub" / f"notes-{user}", None)
        rv = Reviews(db, repos, st, lambda: db.connectors_with_secrets(user), "", "", "", "", user=user)
        pr = Priorities(db, st, "", "", "", "", ["Jordan Lee"] if user == 1 else [], rv, user=user)
        ask = Ask(db, st, "", "", "", "", pr, user=user)
        from types import SimpleNamespace
        services[user] = SimpleNamespace(notes=n, reviews=rv, priorities=pr, ask=ask, day=None)
    return services[user]


pub = Publisher(db, None, hub_out, repos, notes_for=lambda u: svc(u).notes, modules=modules.enabled())
pub.hub = start_modules(pub.modules, ROOT / "hub", db, repos, pub)
code = modules.get("code").hub.store
client = TestClient(build_app(db, svc(1).notes, pub, ADMIN, "i" * 40, repos, for_user=svc))
as1 = {"Authorization": f"Bearer {ADMIN}", "X-User-Id": "1"}
as2 = {"Authorization": f"Bearer {ADMIN}", "X-User-Id": "2"}

ok(client.get("/me", headers={"Authorization": f"Bearer {ADMIN}", "X-User-Id": "9"}).status_code == 403,
   "an unknown user is refused")
user2_org = db.repo("orgs").create("Fabrikam")["id"]  # a code connector needs an organization its person is in
db.repo("orgs").set_member(user2_org, 2, "admin")
for h, org in ((as1, 1), (as2, user2_org)):
    r = client.put("/admin/connectors/github", headers=h, json={"type": "github", "secrets": {"token": f"tok{h['X-User-Id']}"},
                                                                "settings": {"organization": org}})
    ok(r.status_code == 200, f"user {h['X-User-Id']} makes a connector named github")
ok(db.connectors_with_secrets(1)[0]["secrets"]["token"] == "tok1" and db.connectors_with_secrets(2)[0]["secrets"]["token"] == "tok2",
   "same name, separate connectors and secrets")
item = {"id": "msg-1", "kind": "email", "title": "Budget", "body": "the budget", "occurred": 1796100000}
r1 = db.upsert("github", [clean_item(item)], user=1)
r2 = db.upsert("github", [clean_item(dict(item, title="Other budget"))], user=2)
ok(r1["added"] == 1 and r2["added"] == 1, "the same source id is a separate item for each person")
ids = {u: db.recent_items(None, 10, user=u)[0]["item_id"] for u in (1, 2)}
ok(ids[2] == "u2." + ids[1], "the owner's item ids are unchanged; other people's start with u<id>.")
ok([i["title"] for i in client.get("/admin/items", headers=as2).json()["items"]] == ["Other budget"],
   "the item list shows only your own")
r = client.post("/ingest/v1/items", headers={"Authorization": "Bearer " + "i" * 40},
                json={"connector": "github", "items": [dict(item, id="msg-2")]})
ok(r.status_code == 200 and len(db.recent_items(None, 10, user=1)) == 2 and len(db.recent_items(None, 10, user=2)) == 1,
   "collectors (the ingest token) send to the owner")

# settings: personal ones apart, shared ones only by an admin
client.patch("/admin/settings", headers=as2, json={"vip_people": ["Dana"]})
ok(db.settings(2)["vip_people"] == ["Dana"] and db.settings(1)["vip_people"] == [], "personal settings are your own")
r = client.patch("/admin/settings", headers=as2, json={"review_model": "cheap"})
ok(r.status_code == 400 and "admin" in r.json()["error"], "someone who isn't an admin can't change a shared setting")
client.patch("/admin/settings", headers=as1, json={"review_model": "shared-model"})
ok(db.settings(2)["review_model"] == "shared-model", "the admin's change to a shared setting applies to everyone")
ok(client.get("/admin/storage", headers=as2).status_code == 403, "storage is the admin's")
ok(client.get("/admin/ingest-token", headers=as2).status_code == 403, "the collectors' token is the owner's")
ok(client.patch("/me", headers=as2, json={"name": "Priya Shah"}).json()["user"]["name"] == "Priya Shah"
   and client.get("/me", headers=as2).json()["user"] == {"id": 2, "name": "Priya Shah", "admin": False, "sign_in": ""},
   "each person has a name of their own")

# reviews, questions, Focus
db.conn.execute("INSERT INTO reviews (id, user_id, pr_url, status, created) VALUES ('bbbbbbbbbbbb', 1, "
                "'https://github.com/o/r/pull/2', 'done', 1)")
db.conn.commit()
ok(client.get("/reviews/bbbbbbbbbbbb", headers=as1).status_code == 200, "the owner opens their review")
ok(client.get("/reviews/bbbbbbbbbbbb", headers=as2).status_code == 400, "someone else's review is 'no such review'")
ok(client.delete("/reviews/bbbbbbbbbbbb", headers=as2).status_code == 400
   and db.conn.execute("SELECT count(*) FROM reviews").fetchone()[0] == 1, "and can't be deleted by them")
ok([x["id"] for x in client.get("/reviews", headers=as2).json()["reviews"]] == [], "the review list is your own")
r = client.post("/review-rules", headers=as1, json={"name": "Mine", "text": "Check money."})
rule = r.json()["id"]
ok(client.get("/review-rules", headers=as2).json()["rules"] == [], "review rules are your own")
ok(client.put(f"/review-rules/{rule}", headers=as2, json={"name": "Taken", "text": "x"}).status_code == 400,
   "someone else's rule can't be changed")
db.conn.execute("INSERT INTO asks (id, user_id, question, status, created) VALUES ('cccccccccccc', 1, 'Secret q', 'done', 1)")
db.conn.commit()
ok(client.get("/ask/cccccccccccc", headers=as2).status_code == 404 and client.get("/ask", headers=as2).json()["asks"] == [],
   "questions are your own")
for h, text in ((as1, "mine"), (as2, "theirs")):
    client.post("/priorities/notes", headers=h, json={"key": "todo:x", "text": text})
    client.post("/priorities/state", headers=h, json={"key": "todo:x", "changes": {"done": True}})
ok([n["text"] for n in client.get("/priorities/notes?key=todo:x", headers=as2).json()["notes"]] == ["theirs"],
   "Focus notes on the same item are each person's own")
ok(db.conn.execute("SELECT count(*) FROM priority_state WHERE key = 'todo:x'").fetchone()[0] == 2,
   "Focus state on the same key is kept per person")
nid = client.get("/priorities/notes?key=todo:x", headers=as1).json()["notes"][0]["id"]
ok(client.delete(f"/priorities/notes/{nid}", headers=as2).status_code == 404, "someone else's Focus note can't be deleted")

# notes in the new note store
n1 = client.post("/notes", headers=as1, json={"title": "Owner plan", "body": "alpha"}).json()
ok(client.get(f"/notes/{n1['id']}", headers=as2).status_code == 404 and client.get("/notes", headers=as2).json()["notes"] == [],
   "new notes are your own")

# code: the same repository for two people
priyas = db.repo("orgs").create("Contoso")["id"]  # each person's own organization
db.repo("orgs").set_member(priyas, 2, "admin")
repos.discovered(1, "github", 1, [{"key": "github:acme/app", "full_name": "acme/app", "name": "app"}])
repos.discovered(priyas, "github", 2, [{"key": "github:acme/app", "full_name": "acme/app", "name": "app"}])
repos.update(1, ["github:acme/app"], {"searchable": True, "aliases": ["Mine"]})
ok(repos.find("github:acme/app", 2)["aliases"] == [] and not repos.find("github:acme/app", 2)["searchable"],
   "the same repository is separate per person")
s1 = code.begin(1, "github", "github:acme/app", "c1", 1)
code.add_files(s1, [{"path": "a.py", "content": "owner_secret = 1"}], 1)
code.end(s1, "", 1)
try:
    code.add_files(s1, [{"path": "b.py", "content": "x"}], 2)
    ok(False, "a sync can't be used by someone else")
except ValueError:
    ok(True, "a sync can't be used by someone else")

# ------------------------------------------------------------------ 3. the published snapshot carries owners

v = db.version
act = svc(2).priorities.add_note("item:z", "Called the vendor about storage quotas", "Ask the vendor for more quota")
ok(db.version > v, "a Focus note changes the search snapshot")
snap = pub.publish()
s = sqlite3.connect(hub_out / "snapshots" / snap / "sources.db")
owners = {r[0]: r[1] for r in s.execute("SELECT doc_id, user_id FROM docs")}
ok(owners[ids[1]] == 1 and owners[ids[2]] == 2 and owners[f"hub:{n1['id']}"] == 1, "every published document has its owner")
s.close()

# ------------------------------------------------------------------ 4. the search index

from notesearch.notestation import encode_name  # noqa: E402


def ns_item(uid, iid, category, parent, ctime, fields):
    folder = notes / f"{uid}_{iid}"
    (folder / "version" / "text").mkdir(parents=True)
    (folder / "basic.json").write_text(json.dumps({"basic": {"category": category, "parent_id": parent, "ctime": ctime, "acl": {}}}))
    (folder / "git_info.json").write_text(json.dumps({"commit_cnt": 1}))
    (folder / "metatext.json").write_text(json.dumps({"metatext": {}}))
    for k, v in fields.items():
        (folder / "version" / "text" / encode_name(k)).write_text(json.dumps(v))
    return f"{uid}_{iid}"


nb1 = ns_item("1000001", "NB", "notebook", "1000001_#00000000", 1700000000, {"title": "Owner book"})
nb2 = ns_item("1000002", "NB", "notebook", "1000002_#00000000", 1700000000, {"title": "Second book"})
# tags that look like full names count as people; the owner's note also mentions Dana Wu, whom only user 2 knows
ns_item("1000001", "A", "note", nb1, 1796100000, {"title": "Owner daily", "tag": ["Sam Rivera"], "content":
        "<div>Pelican migration, and Dana Wu called</div><div><input type=\"checkbox\" class=\"ns_checkbox\"> Owner task</div>"})
ns_item("1000002", "B", "note", nb2, 1796100000, {"title": "Second daily", "tag": ["Dana Wu"], "content":
        "<div>Pelican rollout</div><div><input type=\"checkbox\" class=\"ns_checkbox\"> Second task</div>"})
ns_item("1000003", "C", "note", "1000003_#00000000", 1796100000, {"title": "Nobody's", "content": "<div>Pelican</div>"})

from notesearch import core, indexer as idx, server  # noqa: E402

ix = idx.Indexer(idx.config.load())
ok(ix.sync(), "the indexer publishes a snapshot")
hits = {u: [r["title"] for r in core.search("pelican", user=u)["results"]] for u in (1, 2)}
ok(hits[1] == ["Owner daily"] and hits[2] == ["Second daily"], f"search finds only your own notes {hits}")
ok(core.search("budget", user=2)["results"][0]["title"] == "Other budget"
   and [r["title"] for r in core.search("budget", user=1)["results"]] == ["Budget", "Budget"],
   "hub documents are searched by their owner only")
ok([r["title"] for r in core.search("pelican", after="2000-01-01", user=1)["results"]] == ["Owner daily"]
   and core.search("pelican", after="2200-01-01", user=1)["results"] == []
   and [r["title"] for r in core.search(after="2000-01-01", user=2)["results"]][:1] != [],
   "an open-ended after date filters without an error")
found = core.search("quotas vendor", user=2)["results"]
ok([(r["title"], r["kind"]) for r in found][:1] == [("Ask the vendor for more quota", "action_note")]
   and "storage **quotas**" in found[0]["snippet"], f"a Focus note is searchable, titled with its item {found[:1]}")
ok(core.search("quotas", user=1)["results"] == [], "and only by its writer")
r_kind = core.search(kind="action_note", user=2)["results"]
ok({r["kind"] for r in r_kind} == {"action_note"} and len(r_kind) == 2
   and "Ask the vendor for more quota" in [r["title"] for r in r_kind],
   "Focus notes have a kind of their own")
svc(2).priorities.delete_note(act["id"])
pub.publish()
ok(ix.sync(), "the indexer takes the new hub snapshot")
core.reader._checked = 0  # read the new index now, not at the next periodic check
ok(core.search("quotas vendor", user=2)["results"] == [], "a deleted Focus note leaves search")
ok(not any("Nobody" in t for t in hits[1] + hits[2]), "Note Station items of an account no user was given are left out")
try:
    core.note("1000001_A", user=2)
    ok(False, "someone else's note can't be opened")
except core.QueryError as e:
    ok(e.status == 404, "someone else's note is not found")
ok(core.note("1000001_A", user=1)["title"] == "Owner daily", "your own note opens")
ok([i["text"] for i in core.open_items(user=2)["items"]] == ["Second task"], "to-dos are your own")
ok({p["name"] for p in core.people(user=2)} == {"Dana Wu"} and {p["name"] for p in core.people(user=1)} == {"Sam Rivera"},
   "people are counted per person: a name only someone else knows doesn't tag your notes")
ok([n["name"] for n in core.notebooks(user=2)] == ["Second book"], "notebooks are your own")
day = core.note("1000001_A", user=1)["date"]
listed = {u: {n["note_id"] for n in core.notes_on(day, user=u)["notes"]} for u in (1, 2)}
ok("1000001_A" in listed[1] and ids[1] in listed[1] and not any(i.startswith("u2.") or i == "1000002_B" for i in listed[1])
   and listed[2] == {"1000002_B", ids[2]}, f"a day lists only your notes and items {listed}")
try:
    core.search("pelican")
    ok(False, "a search without a user is refused")
except TypeError:
    ok(True, "a search without a user is refused (user is required)")

# ------------------------------------------------------------------ 5. the server decides who is asking

app = server.Auth(server.build_http_app(), "m" * 40, web_open=True, admin_token=ADMIN)
web = TestClient(app)
search = lambda h: [r["title"] for r in web.get("/api/v1/search?q=pelican", headers=h).json()["results"]]
ok(search({}) == ["Owner daily"], "the open web UI is the owner")
ok(search({"X-User-Id": "2"}) == ["Owner daily"], "X-User-Id from a browser is ignored")
ok(search({"Authorization": "Bearer " + "m" * 40, "X-User-Id": "2"}) == ["Owner daily"],
   "the MCP token is the owner's, whatever X-User-Id says")
ok(search({"Authorization": f"Bearer {ADMIN}", "X-User-Id": "2"}) == ["Second daily"],
   "an internal service with ADMIN_TOKEN asks on behalf of the user it names")
ok(web.get("/api/v1/search?q=pelican", headers={"Authorization": f"Bearer {ADMIN}"}).status_code == 400,
   "ADMIN_TOKEN without X-User-Id is refused")
closed = TestClient(server.Auth(server.build_http_app(), "m" * 40, web_open=False, admin_token=ADMIN))
ok(closed.get("/api/v1/search?q=pelican").status_code == 401, "without WEB_OPEN, a request with no token is refused")
ok(web.get("/api/v1/admin/status", headers={"Authorization": f"Bearer {ADMIN}", "X-User-Id": "2"}).status_code == 403,
   "the enricher's settings are the admin's")

# signed in through the gate (oauth2-proxy sends Basic <e-mail>:<SSO_GATE_SECRET>); the hub says who that is
import asyncio
import base64
GATE = "g" * 40
asked = []


async def fake_sign_in(email, name=""):
    asked.append((email, name))
    return {"owner@example.com": 1, "second@example.com": 2}.get(email.lower())

gated = TestClient(server.Auth(server.build_http_app(), "m" * 40, web_open=False, admin_token=ADMIN,
                               sso_secret=GATE, sign_in=fake_sign_in))
basic = lambda name, secret=GATE: {"Authorization": "Basic " + base64.b64encode(f"{name}:{secret}".encode()).decode()}
gsearch = lambda h: gated.get("/api/v1/search?q=pelican", headers=h)
ok([r["title"] for r in gsearch(basic("Owner@Example.com")).json()["results"]] == ["Owner daily"],
   "signed in with the owner's e-mail (any case): the owner")
ok([r["title"] for r in gsearch({**basic("second@example.com"), "X-User-Id": "1"}).json()["results"]] == ["Second daily"],
   "signed in as the second person: them, whatever X-User-Id says")
gsearch({**basic("second@example.com"), "X-Forwarded-Preferred-Username": "priya"})
ok(asked[-1] == ("second@example.com", "priya"), "the gate's user name goes to the hub, for a new person's name")
r = gsearch(basic("stranger@example.com"))
ok(r.status_code == 403 and "stranger@example.com" in r.json()["error"] and "Settings" in r.json()["error"],
   "signed in but the hub doesn't know them (and adds nobody): refused, and told what to do")
n = len(asked)
ok(gsearch(basic("owner@example.com", "x" * 40)).status_code == 401 and len(asked) == n,
   "the gate's header with the wrong secret is refused, without asking the hub")
ok(gsearch({}).status_code == 401, "no sign-in and no token: refused")
ok(gsearch({"Authorization": "Basic !!notbase64"}).status_code == 401, "a broken Basic header is refused")
ok(gsearch(basic("")).status_code == 401, "an empty user name is refused")
ok(gated.post("/mcp", headers=basic("owner@example.com"), json={}).status_code == 401,
   "the gate's sign-in never opens /mcp: that needs a token")
ok(gsearch({"Authorization": "Bearer " + "m" * 40}).status_code == 200, "the MCP token still works for the API")
nogate = TestClient(server.Auth(server.build_http_app(), "m" * 40, web_open=False, admin_token=ADMIN, sign_in=fake_sign_in))
ok(nogate.get("/api/v1/search?q=pelican", headers=basic("owner@example.com")).status_code == 401,
   "without SSO_GATE_SECRET, a Basic header means nothing")

# the hub: sign-in e-mails, and new people on their first sign-in
from notesearch.hub.app import link_owner_sign_in  # noqa: E402
svc_h = {"Authorization": f"Bearer {ADMIN}", "X-User-Id": "1"}
web_h = {**svc_h, "X-Via": "web"}
ok(client.post("/sign-in", headers=web_h, json={"email": "x@example.com"}).status_code == 404,
   "the sign-in lookup is the search server's alone, not a page's")
ok(link_owner_sign_in(db, "Owner@Example.com") and db.user(1)["sign_in"] == "owner@example.com",
   "SSO_ADMIN_EMAIL links the owner (lower case)")
ok(link_owner_sign_in(db, "other@example.com") == "" and db.user(1)["sign_in"] == "owner@example.com",
   "once the owner has a sign-in, SSO_ADMIN_EMAIL changes nothing (Settings decides)")
r = client.post("/sign-in", headers=svc_h, json={"email": "OWNER@example.com"})
ok(r.status_code == 200 and r.json()["id"] == 1 and not r.json()["created"], "the owner's e-mail is the owner")
before = len(db.users())
r = client.post("/sign-in", headers=svc_h, json={"email": "robin@example.com", "name": "robin.park"})
ok(r.status_code == 200 and r.json()["created"] and r.json()["name"] == "robin.park" and len(db.users()) == before + 1,
   "a new e-mail becomes a new person, named from the gate")
robin = r.json()["id"]
ok(not db.user(robin)["admin"] and db.repo("orgs").orgs_of(robin) == [], "a new person is no admin and in no organization")
r = client.post("/sign-in", headers=svc_h, json={"email": "robin@example.com"})
ok(r.json()["id"] == robin and not r.json()["created"] and len(db.users()) == before + 1, "signing in again: the same person")
r = client.post("/sign-in", headers=svc_h, json={"email": "jordan@example.com"})
ok(r.json()["name"] == "jordan", "with no name from the gate, the e-mail's first part")
ok(client.post("/sign-in", headers=svc_h, json={"email": "not an email"}).status_code == 400, "a bad e-mail is refused")
ok(client.patch("/admin/settings", headers=as2, json={"signin_create_people": False}).status_code == 400,
   "only an admin turns new people on sign-in off")
client.patch("/admin/settings", headers=as1, json={"signin_create_people": False})
n = len(db.users())
ok(client.post("/sign-in", headers=svc_h, json={"email": "nobody@example.com"}).status_code == 404 and len(db.users()) == n,
   "with the switch off, someone unknown is refused and nobody is added")
ok(client.post("/sign-in", headers=svc_h, json={"email": "robin@example.com"}).status_code == 200,
   "people already known still sign in with it off")
client.patch("/admin/settings", headers=as1, json={"signin_create_people": True})
ok(client.patch("/admin/users/2", headers=as2, json={"sign_in": "x@example.com"}).status_code == 403,
   "only a hub admin sets sign-in e-mails")
r = client.patch("/admin/users/2", headers=as1, json={"sign_in": "Priya@Example.com"})
ok(r.status_code == 200 and r.json()["sign_in"] == "priya@example.com", "the admin sets someone's sign-in e-mail")
ok(client.post("/sign-in", headers=svc_h, json={"email": "priya@example.com"}).json()["id"] == 2,
   "and then they sign in as themselves")
r = client.patch("/admin/users/2", headers=as1, json={"sign_in": "robin@example.com"})
ok(r.status_code == 400 and db.user(2)["sign_in"] == "priya@example.com", "two people can't share a sign-in e-mail")
ok(client.patch("/admin/users/99", headers=as1, json={"sign_in": ""}).status_code == 404, "an unknown person: 404")
ok(client.patch("/admin/users/2", headers=as1, json={"sign_in": ""}).json()["sign_in"] == "", "a sign-in can be taken away")
ok(all("sign_in" not in u for u in client.get("/admin/users", headers=as2).json()["users"]),
   "an organization admin sees names, not sign-in e-mails")
ok(any(u.get("sign_in") == "robin@example.com" for u in client.get("/admin/users", headers=as1).json()["users"]),
   "the hub admin sees sign-in e-mails")
r = client.post("/admin/users", headers=as1, json={"name": "Sam Rivera", "sign_in": "ROBIN@example.com"})
ok(r.status_code == 400, "adding someone with an e-mail already in use is refused")
print("all good")
