"""Claude writing notes through the MCP tools (the Notes tab only).

1. The note store: append (end of note, end of a heading's section, a new heading), an exact-passage edit that must
   match once, and who made each version ("claude" or you).
2. The hub: writes from Claude need the person's "mcp_write_notes" setting, are limited per hour, and can't delete.
3. The MCP tools: create_note, append_to_note, update_note, add_attachment and get_note's live read.
"""
import base64
import os
import sys
import tempfile
import time
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(tempfile.mkdtemp())
for n in ("notes", "data", "published", "local", "hub-pub", "enrich"):
    (ROOT / n).mkdir(parents=True)
os.environ.update(NOTES_DIR=str(ROOT / "notes"), DATA_DIR=str(ROOT / "data"), PUBLISHED_DIR=str(ROOT / "published"),
                  LOCAL_DIR=str(ROOT / "local"), HUB_DIR=str(ROOT / "hub-pub"), ENRICH_DIR=str(ROOT / "enrich"),
                  OWNER_NAMES="Jordan Lee", TZ="UTC", MCP_TOKEN="m" * 40, ADMIN_TOKEN="a" * 40,
                  NOTE_STATION_USERS="", HUB_URL="http://hub.test")

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from notesearch import server  # noqa: E402
from notesearch.hub import app as hub_app  # noqa: E402
from notesearch.hub.app import Publisher, build_app  # noqa: E402
from notesearch.hub.notes import NoteError, NoteStore  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402

ADMIN = "a" * 40


def ok(cond, what):
    if not cond:
        print("FAILED:", what)
        sys.exit(1)
    print("ok:", what)


def fails(fn, *args, status=None, words=""):
    try:
        fn(*args)
    except (NoteError, ToolError) as e:
        return (status is None or getattr(e, "status", status) == status) and words in str(e)
    return False


# ------------------------------------------------------------------ 1. the note store

store = NoteStore(ROOT / "hub-notes", ZoneInfo("UTC"))
daily = "## Meetings\n\n### Standup\n- shipped the export\n\n## To-dos\n- [ ] review the plan\n\n## Notes\nquiet day\n"
n = store.create({"title": "Daily 12/9/26", "body": daily})
nid = n["id"]
ok(n["edited_by"] == "", "a note you make has no author mark")

n = store.append(nid, "- [ ] send the retry design", heading="To-dos", by="claude")
ok(n["body"].split("## Notes")[0].rstrip().endswith("- [ ] review the plan\n- [ ] send the retry design"),
   f"append under a heading: at the end of that section, before the next heading {n['body']!r}")
ok("quiet day" in n["body"] and n["body"].count("## To-dos") == 1, "the rest of the note is unchanged")
n = store.append(nid, "- talked about the cache", heading="standup", by="claude")
ok("- shipped the export\n- talked about the cache\n\n## To-dos" in n["body"],
   "a deeper heading's section ends at the next heading at its level or above")
n = store.append(nid, "Follow up with the platform team.", heading="Follow-ups", by="claude")
ok(n["body"].rstrip().endswith("## Follow-ups\nFollow up with the platform team."), "a missing heading is added at the end")
n = store.append(nid, "Last line.", by="claude")
ok(n["body"].rstrip().endswith("platform team.\n\nLast line."), "no heading: the end of the note")
ok(fails(store.append, nid, "  ", "", "claude", words="empty"), "empty text is refused")

n = store.replace_text(nid, "quiet day", "busy day", by="claude")
ok("busy day" in n["body"] and "quiet day" not in n["body"], "an exact passage is changed")
ok(fails(store.replace_text, nid, "no such words", "x", "claude", status=409, words="not in the note"),
   "a passage that isn't there (an old copy of the note) is refused")
ok(fails(store.replace_text, nid, "- [ ]", "- [x]", "claude", status=409, words="2 times"),
   "a passage that's there twice is refused")

store.update(nid, {"body": n["body"] + "my own line\n"})
ok(store.get(nid)["edited_by"] == "", "your own save clears the mark")
hist = store.history(nid)
ok(hist[0]["by"] == "claude" and {h["by"] for h in hist} == {"claude", ""},
   "the history says which versions came from Claude")

# ------------------------------------------------------------------ 2. the hub's rules

db = HubDB(ROOT / "hub" / "hub.db")
pub = Publisher(db, store, ROOT / "hub-pub")
hub = build_app(db, store, pub, ADMIN, "i" * 40)
client = TestClient(hub)
me = {"Authorization": f"Bearer {ADMIN}", "X-User-Id": "1"}
claude = {**me, "X-Written-By": "claude"}

r = client.post("/notes", headers=claude, json={"title": "From Claude"})
ok(r.status_code == 403 and "turned off" in r.json()["error"], "off by default: Claude can't write")
ok(client.post(f"/notes/{nid}/append", headers=claude, json={"text": "x"}).status_code == 403, "append too")
ok(client.post("/notes", headers=me, json={"title": "Mine"}).status_code == 201, "you still can")
ok(client.patch("/admin/settings", headers=me, json={"mcp_write_notes": "yes"}).status_code == 400,
   "the setting is true or false")
ok(client.patch("/admin/settings", headers=me, json={"mcp_write_notes": True}).status_code == 200, "turned on")
ok(client.post("/notes", headers=claude, json={"title": "From Claude"}).status_code == 201, "now Claude can")
ok(client.delete(f"/notes/{nid}", headers=claude).status_code == 403 and store.get(nid), "but never delete")
ok(client.patch("/admin/settings", headers=me, json={"mcp_writes_per_hour": 1001}).status_code == 400, "the limit is 0-1000")
client.patch("/admin/settings", headers=me, json={"mcp_writes_per_hour": 3})
r = client.post(f"/notes/{nid}/append", headers=claude, json={"text": "two"})
r = client.post(f"/notes/{nid}/append", headers=claude, json={"text": "three"})
r = client.post(f"/notes/{nid}/append", headers=claude, json={"text": "four"})
ok(r.status_code == 429 and "last hour" in r.json()["error"], "writes are limited per hour")
ok(client.post(f"/notes/{nid}/append", headers=me, json={"text": "mine"}).status_code == 200, "your own aren't")
client.patch("/admin/settings", headers=me, json={"mcp_writes_per_hour": 60})
hub = build_app(db, store, pub, ADMIN, "i" * 40)  # a fresh count
client = TestClient(hub)

# ------------------------------------------------------------------ 3. the MCP tools


class Hub:
    """The MCP server's hub client, pointed at the test hub."""

    def __init__(self, url):
        assert url == "http://hub.test", url  # the tools call HUB_URL

    def __enter__(self):
        return client

    def __exit__(self, *exc):
        return False


server._hub_client = Hub
out = server.create_note("Retry design", "## Plan\n- backoff\n", notebook="Projects", tags=["ledger"])
new_id = out.split("note_id hub:")[1].split(",")[0]
ok(out.startswith("Created 'Retry design'") and store.get(new_id)["edited_by"] == "claude", f"create_note: {out}")
out = server.append_to_note(f"hub:{new_id}", "- jitter", heading="Plan")
ok("- backoff\n- jitter" in store.get(new_id)["body"], "append_to_note takes the search id (hub:n_...)")
out = server.update_note(f"u1.hub:{new_id}", old_text="- jitter", new_text="- full jitter", title="Retry design v2")
n = store.get(new_id)
ok("- full jitter" in n["body"] and n["title"] == "Retry design v2", "update_note: a passage and the title")
ok(fails(server.update_note, new_id, "- nothing like this", "x", words="read it again"),
   "update_note passes the hub's refusal on")
ok(fails(server.update_note, new_id, words="Give old_text"), "update_note needs something to change")
ok(fails(server.append_to_note, "12345", "x", words="read only"), "Note Station notes can't be changed")
ok(fails(server.append_to_note, "hub:n_20261209_zzzzzz", "x"), "an unknown note")

png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 64).decode()
out = server.add_attachment(new_id, "diagram.png", png, encoding="base64", heading="Plan")
n = store.get(new_id)
ok(n["files"] == ["diagram.png"] and "- full jitter\n![diagram.png](files/diagram.png)" in n["body"],
   f"add_attachment: an image, shown in its section {out}")
server.add_attachment(new_id, "numbers.csv", "a,b\n1,2\n", add_link=True)
n = store.get(new_id)
ok("numbers.csv" in n["files"] and "[numbers.csv](files/numbers.csv)" in n["body"]
   and (store.root / "files" / new_id / "numbers.csv").read_text() == "a,b\n1,2\n", "a text file, as a link")
ok(fails(server.add_attachment, new_id, "x.png", "not base64!", "base64", words="base64"), "bad base64 is refused")
server.MAX_ATTACHMENT_BYTES = 10
ok(fails(server.add_attachment, new_id, "big.txt", "x" * 11, words="10 MB"), "attachments have a size limit")

text = server.get_note(f"hub:{new_id}")
ok(text.startswith("# Retry design v2") and "(last change by Claude)" in text and "![diagram.png]" in text
   and "Attached files: diagram.png, numbers.csv" in text, "get_note reads a Notes tab note as it is now")

client.patch("/admin/settings", headers=me, json={"mcp_write_notes": False})
ok(fails(server.create_note, "Again", words="turned off"), "turned off again: the tools say so")
ok("Retry design v2" in server.get_note(new_id), "reading still works")
print("all good")
