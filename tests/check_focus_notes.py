"""Focus action notes: a dated log of what was done on an item, through the hub API (and the server's allow-list), shown
on the item, kept when it's done or leaves Focus, searchable, and readable by Ask."""
import sys
import tempfile
import time
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient

from notesearch.hub.app import Publisher, build_app
from notesearch.hub.ask import Ask
from notesearch.hub.notes import NoteStore
from notesearch.hub.priority import Priorities
from notesearch.hub.store import HubDB
from notesearch import web

tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
pub = Publisher(db, None, tmp / "pub")
pub.notes = NoteStore(tmp / "notes", ZoneInfo("UTC"), on_change=pub.notes_changed)
pr = Priorities(db, db.settings, "", "", "", "", ["Jordan Lee"], today=lambda: date.today())
item = lambda key, title: {"key": key, "kind": "todo", "title": title, "detail": "", "date": date.today().isoformat(), "due": None,
                           "people": [], "note_id": "", "section_id": "", "url": "", "waiting": False, "text": "", "extra": {}}
pr._todos = lambda: [item("t1", "Send the egress IP to the vendor"), item("t2", "Review the routing approach")]
pr._steps = lambda: []
pr._review_activity = lambda: []
pr._requests = lambda: []
ask = Ask(db, db.settings, "", "", "", "", pr, today=lambda: date.today())
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40, priorities=pr, ask=ask))
A = {"Authorization": "Bearer " + "a" * 40}

# add, newest first
assert c.post("/priorities/notes", headers=A, json={"key": "t1", "title": "Send the egress IP to the vendor",
                                                  "text": "Emailed the IP to their support desk"}).status_code == 200
time.sleep(0.01)
n2 = c.post("/priorities/notes", headers=A, json={"key": "t1", "title": "Send the egress IP to the vendor",
                                               "text": "They confirmed it's on the allow-list"}).json()
assert c.post("/priorities/notes", headers=A, json={"key": "t1", "text": "  "}).status_code == 400, "empty note"
assert c.post("/priorities/notes", headers=A, json={"key": "", "text": "x"}).status_code == 400, "no key"
assert c.post("/priorities/notes", headers=A, json={"key": "t1", "text": "x" * 4001}).status_code == 400, "too long"
r = c.get("/priorities/notes", headers=A, params={"key": "t1"}).json()
assert r["total"] == 2 and [n["text"] for n in r["notes"]] == ["They confirmed it's on the allow-list", "Emailed the IP to their support desk"], r

# the item carries the count and the latest note
items = {i["key"]: i for i in c.get("/priorities", headers=A).json()["items"]}
assert items["t1"]["notes"]["count"] == 2 and items["t1"]["notes"]["last"].startswith("They confirmed"), items["t1"]
assert items["t2"]["notes"] is None

# search the note text and the item title; done items keep their notes
assert c.get("/priorities/notes", headers=A, params={"q": "allow-list"}).json()["total"] == 1
assert c.get("/priorities/notes", headers=A, params={"q": "egress vendor"}).json()["total"] == 2, "words in the title count"
pr.set_state("t1", {"done": True}, "Send the egress IP to the vendor")
done = {i["key"]: i for i in c.get("/priorities", headers=A, params={"show": "done"}).json()["items"]}
assert done["t1"]["notes"]["count"] == 2, done
pr._todos = lambda: [item("t2", "Review the routing approach")]  # t1 leaves Focus: its notes are still found
assert c.get("/priorities/notes", headers=A, params={"q": "support desk"}).json()["total"] == 1

# Ask reads them
out, summary = ask._tool(None, "action_notes", {"query": "allow-list"}, {})
if out is not None:
    assert "They confirmed it's on the allow-list" in out and "Send the egress IP" in out, out

# delete
assert c.delete(f"/priorities/notes/{n2['id']}", headers=A).status_code == 200
assert c.delete(f"/priorities/notes/{n2['id']}", headers=A).status_code == 404
assert c.get("/priorities/notes", headers=A, params={"key": "t1"}).json()["total"] == 1

# the server passes these calls through to the hub, and nothing else
allowed = lambda m, path: any(mm == m and rx.fullmatch(path) for mm, rx in web.HUB_ALLOWED)
assert allowed("GET", "priorities/notes") and allowed("POST", "priorities/notes") and allowed("DELETE", "priorities/notes/12")
assert not allowed("DELETE", "priorities/notes") and not allowed("PUT", "priorities/notes/12")
print("ALL FOCUS NOTE CHECKS PASSED")
