"""A chat's thread: each day of a Teams chat is its own document, and the thread joins them, so one conversation can be
searched on its own across all its days. The hub publishes it, the indexer stores it, search filters on it, and the
REST API and MCP tool pass it through."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
subprocess.run([sys.executable, str(Path(__file__).with_name("check_end_to_end.py")), str(ROOT)], check=True,
               capture_output=True)
os.environ.update(NOTES_DIR=str(ROOT / "notes"), DATA_DIR=str(ROOT / "data"), PUBLISHED_DIR=str(ROOT / "published"),
                  LOCAL_DIR=str(ROOT / "local-server"), HUB_DIR=str(ROOT / "hub"),
                  OWNER_NAMES="Jordan Lee,Jordan", TZ="Europe/London", MCP_TOKEN="x" * 40)

from notesearch import config, core, indexer  # noqa: E402
from notesearch.repos import notes as store  # noqa: E402
from notesearch.hub.app import Publisher, thread_of  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402
from notesearch.users import OWNER  # noqa: E402

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


# which conversation an item is a day of
row = lambda **k: {"kind": "chat", "connector": "teams", "metadata": "{}", "external_id": "", **k}
ok(thread_of(row(metadata=json.dumps({"chat_id": "19:abc"}))) == "teams:19:abc", "a chat's id")
ok(thread_of(row(external_id="19:abc|2026-12-08")) == "teams:19:abc", "or the id before the day")
ok(thread_of(row(metadata=json.dumps({"channel_id": "c1"}))) == "teams:c1", "a channel")
ok(thread_of(row(kind="email", metadata=json.dumps({"chat_id": "x"}))) == "", "only chats")
ok(thread_of(row(metadata="not json")) == "", "bad metadata")
ok(thread_of(row(kind="document", metadata=json.dumps({"chat_id": "19:abc", "file_url": "u"}))) == "teams:19:abc",
   "a file shared in the chat joins it")
ok(thread_of(row(kind="document", external_id="19:abc|2026-12-08")) == "", "a document with no chat id doesn't")

# a group chat on two days, and another chat that mentions the same vault
hub = HubDB(ROOT / "hub.db")
hub.save_connector("teams", {"type": "push", "runs_on": "nas"})
day = lambda d: {"2026-12-08": 1796731200.0, "2026-12-09": 1796817600.0}[d]


def chat(chat_id, name, d, body):
    return {"external_id": f"{chat_id}|{d}", "kind": "chat", "title": f"{name} ({d})", "body": body, "format": "text",
            "url": "", "container": "Teams chat", "people": ["Sam Rivera"], "occurred": day(d), "modified": day(d),
            "metadata": {"chat_id": chat_id}, "hash": hashlib.sha1(body.encode()).hexdigest()}


hub.upsert("teams", [
    chat("19:access", "Contractor Access", "2026-12-08", "17:00 Jordan Lee: I don't have the officer role on vault-qa-01."),
    chat("19:access", "Contractor Access", "2026-12-09", "08:52 Sam Rivera: DevOps can create the key in vault-qa-01."),
    chat("19:other", "Chat with Priya Shah", "2026-12-09", "10:00 Priya Shah: vault-qa-01 is in the plan."),
    # a file shared in the access chat (the Teams agent's Part A3): its own document, in the chat's thread
    {"external_id": "file|https://example.sharepoint.com/Chat Files/Access runbook.pdf", "kind": "document",
     "title": "Access runbook.pdf", "body": "Request the officer role through the access portal.", "format": "text",
     "url": "", "container": "Contractor Access", "people": ["Sam Rivera"], "occurred": day("2026-12-09"),
     "modified": day("2026-12-09"), "metadata": {"chat_id": "19:access", "file_url": "x"}, "hash": "f1"},
])
Publisher(hub, None, ROOT / "hub").publish()
snap = (ROOT / "hub" / "CURRENT").read_text().strip()
pub = sqlite3.connect(ROOT / "hub" / "snapshots" / snap / "sources.db")
threads = dict(pub.execute("SELECT title, thread FROM docs"))
ok(threads["Contractor Access (2026-12-08)"] == threads["Contractor Access (2026-12-09)"] == "teams:19:access",
   "the hub publishes the thread", threads)
ok(threads["Chat with Priya Shah (2026-12-09)"] == "teams:19:other", "each chat its own", threads)

# an index built before threads existed: the column is added and chats are read again once
cfg = config.load()
ix = indexer.Indexer(cfg)
ix.sync()
conn = store.connect(cfg.data_dir / "notes.db")
ok(dict(conn.execute("SELECT title, thread FROM documents WHERE thread != ''"))["Contractor Access (2026-12-09)"]
   == "teams:19:access", "the indexer stores it")
# a hub document indexed before threads existed (no "|thread" in its signature) is read again to get its thread
conn.execute("UPDATE items SET signature = replace(signature, '|thread', '') WHERE category = 'hub'")
conn.execute("UPDATE documents SET thread = ''")
conn.commit()
conn.close()
Publisher(hub, None, ROOT / "hub").publish()  # the next hub snapshot (the hub publishes one when it starts)
ix.sync()
conn = store.connect(cfg.data_dir / "notes.db")
ok(conn.execute("SELECT count(*) FROM documents WHERE thread != ''").fetchone()[0] == 4, "older chats (and the shared file) get theirs")
conn.close()
# and an older notes.db gets the column
old = sqlite3.connect(ROOT / "old-notes.db")
table = store.SCHEMA[store.SCHEMA.index("CREATE TABLE IF NOT EXISTS documents"):]
table = table[:table.index(");") + 2]
old.execute(table.replace(",  -- link to the original", "  -- link to the original").split("    thread")[0] + ")")
old.commit()
old.close()
ok("thread" in [r[1] for r in store.connect(ROOT / "old-notes.db").execute("PRAGMA table_info(documents)")],
   "the column is added to an older notes.db")

# search: everywhere, then within the one conversation
everything = core.search("vault-qa-01", user=OWNER)
ok(everything["total"] == 3, "the words are in three chat days", everything["total"])
hit = next(h for h in everything["results"] if h["title"].startswith("Contractor Access"))
ok(hit["thread"] == "teams:19:access", "a result names its thread", hit)
inside = core.search("vault-qa-01", user=OWNER, thread=hit["thread"])
ok(sorted(h["title"] for h in inside["results"]) == ["Contractor Access (2026-12-08)", "Contractor Access (2026-12-09)"],
   "only that conversation, both days", inside["results"])
ok(core.search("", user=OWNER, thread=hit["thread"])["total"] == 3, "all of it, without words (the file too)")
in_file = core.search("access portal", user=OWNER, thread=hit["thread"])
ok(in_file["results"][0]["title"] == "Access runbook.pdf" and in_file["results"][0]["kind"] == "document",
   "searching the chat finds what is in its files, first",
   in_file["results"])
ok(core.search("vault-qa-01", user=OWNER, thread="teams:nope")["total"] == 0, "an unknown thread finds nothing")
ok(core.search("vault-qa-01", user=2, thread=hit["thread"])["total"] == 0, "someone else's thread finds nothing")
ok(core.note(hit["note_id"], user=OWNER)["thread"] == "teams:19:access", "the reader has it too")

# the REST API and the MCP tool pass it through
from starlette.applications import Starlette  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from notesearch import server, web  # noqa: E402


class AsOwner:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        scope["notesearch.user"] = OWNER
        await self.app(scope, receive, send)


api = TestClient(AsOwner(Starlette(routes=web.routes())))
r = api.get("/api/v1/search", params={"q": "vault-qa-01", "thread": hit["thread"]}).json()
ok(r["total"] == 2 and all(h["thread"] == hit["thread"] for h in r["results"]), "REST API", r)
text = server.search_notes("vault-qa-01", thread=hit["thread"])
ok("Chat with Priya Shah" not in text and "thread: teams:19:access" in text, "MCP tool", text)
# facets: the word matches counted per kind, person, notebook and month; each ignores its own filter
fac = core.search("vault-qa-01", user=OWNER, facets=True)["facets"]
ok(fac["kind"] == [["chat", 3]], "kinds", fac)
ok(dict(fac["person"]).get("Sam Rivera") == 3, "people", fac)
ok(fac["month"] == [["2026-12", 3]], "months", fac)
ok(core.search("vault-qa-01", user=OWNER, kind="chat", facets=True)["facets"]["kind"] == [["chat", 3]],
   "a facet ignores its own filter")
ok("facets" not in core.search("vault-qa-01", user=OWNER), "only when asked")
ok("Matching sections by" not in server.search_notes("vault-qa-01"), "the MCP tool leaves out one-value facets")
ok("Matching sections by kind: " in server.search_notes(""), "and says where the matches are when they differ")

# a search index of an older format is rebuilt from notes.db, which stays
conn = store.connect(cfg.data_dir / "notes.db")
docs_before = conn.execute("SELECT count(*) FROM documents").fetchone()[0]
conn.execute("UPDATE meta SET value = '3' WHERE key = 'index_version'")
conn.commit()
conn.close()
ix.notes.close()
ix = indexer.Indexer(cfg)
ok(ix._republish, "an outdated search index is rebuilt and published")
ok(ix.notes.get_meta("index_version") == indexer.INDEX_VERSION, "and marked current")
ix.sync()
conn = store.connect(cfg.data_dir / "notes.db")
ok(conn.execute("SELECT count(*) FROM documents").fetchone()[0] == docs_before, "notes.db was kept")
conn.close()
ok(core.search("vault-qa-01", user=OWNER, thread=hit["thread"])["total"] == 2, "search works on the rebuilt index")
print(f"{checks} checks: ALL THREAD CHECKS PASSED")
