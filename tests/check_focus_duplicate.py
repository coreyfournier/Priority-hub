"""Focus items closed as a duplicate: they leave Focus like done ones, but stay marked as "nothing was done", and a
duplicate doesn't close the item it was merged into."""
import tempfile
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient

from notesearch.hub.app import Publisher, build_app
from notesearch.hub.notes import NoteStore
from notesearch.hub.priority import Priorities
from notesearch.hub.store import HubDB

tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
pub = Publisher(db, None, tmp / "pub")
pub.notes = NoteStore(tmp / "notes", ZoneInfo("UTC"), on_change=pub.notes_changed)
pr = Priorities(db, db.settings, "", "", "", "", ["Jordan Lee"], today=lambda: date.today())
item = lambda key, title, extra=None: {"key": key, "kind": "todo", "title": title, "detail": "", "people": [],
                                       "date": date.today().isoformat(), "due": None, "note_id": "", "section_id": "",
                                       "url": "", "waiting": False, "text": "", "extra": extra or {}}
pr._todos = lambda: [item("a", "Send the rollout plan"), item("b", "Send the rollout plan", {"same_as": ["c"]}),
                     item("c", "Send rollout plan"), item("d", "Review the budget")]
for f in ("_steps", "_review_activity", "_requests", "_tickets", "_my_prs"):
    setattr(pr, f, lambda: [])
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40, priorities=pr))
A = {"Authorization": "Bearer " + "a" * 40}
checks = 0


def ok(cond, what):
    global checks
    assert cond, what
    checks += 1


def show(s):
    return {i["key"]: i for i in c.get("/priorities", headers=A, params={"show": s}).json()["items"]}


state = lambda key, changes: c.post("/priorities/state", headers=A, json={"key": key, "changes": changes, "title": key})

ok(state("a", {"duplicate": True}).status_code == 200, "close as duplicate")
ok("a" not in show("open"), "a duplicate leaves Focus")
done = show("done")
ok(done["a"]["closed_as"] == "duplicate", f"and is listed as a duplicate {done.get('a')}")
ok(state("d", {"done": True}).status_code == 200 and show("done")["d"]["closed_as"] == "", "done is still done")

ok(state("c", {"duplicate": True}).status_code == 200, "close c as a duplicate")
ok("b" in show("open"), "a duplicate doesn't close the item it was merged into")
state("c", {"done": True})
ok("b" not in show("open") and show("done")["c"]["closed_as"] == "", "done on a merged copy still closes it")

ok(state("a", {"duplicate": False}).status_code == 200 and "a" in show("open"), "reopen a duplicate")
state("a", {"done": True})
state("a", {"done": False})
state("a", {"duplicate": True})
state("a", {"done": True})
ok(show("done")["a"]["closed_as"] == "", "marking it done afterwards replaces the duplicate")

state("a", {"done": False})
pr._todos = lambda: [item("d", "Review the budget")]
state("a", {"duplicate": True})
ok(show("done")["a"]["closed_as"] == "duplicate", "a duplicate no longer in Focus keeps its mark in the history")
ok(state("a", {"bogus": 1}).status_code == 400, "unknown fields still refused")
print(f"{checks} checks: ALL FOCUS DUPLICATE CHECKS PASSED")
