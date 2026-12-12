"""Carrying Focus over when to-dos move to other notes (Note Station -> the Notes tab): step "record" lists the to-dos
Focus has done something with; step "apply", after the move, gives each one's state, first-seen time and notes to the
same to-do in its new note (matched by note and text), and reports what it couldn't match."""
import hashlib
import json
import tempfile
import time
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
pr._steps = lambda: []
pr._review_activity = lambda: []
pr._requests = lambda: []


def todo(note_id, section, text):
    key = "todo:" + hashlib.sha1(f"{note_id}/{section}|{text}".encode()).hexdigest()[:16]
    return {"key": key, "kind": "todo", "title": text, "detail": "", "date": date.today().isoformat(), "due": None,
            "people": [], "note_id": note_id, "section_id": f"{note_id}/{section}", "url": "", "waiting": False,
            "extra": {}}


# before: two Note Station notes (ids as search knows them)
old = [todo("1000001_A", "goals~1", "Send the egress IP to the vendor"),
       todo("1000001_A", "goals~1", "Book the design review"),
       todo("1000001_B", "~1", "Renew the certificate"),
       todo("1000001_B", "~1", "Untouched item")]
listed = {"now": old}
pr._todos = lambda days=None: listed["now"]
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40, priorities=pr))
A = {"Authorization": "Bearer " + "a" * 40}

pr.set_state(old[0]["key"], {"pinned": True, "band": "P1"}, old[0]["title"])
pr.set_state(old[1]["key"], {"done": True}, old[1]["title"])
c.post("/priorities/notes", headers=A, json={"key": old[2]["key"], "title": old[2]["title"], "text": "Asked the vendor"})
pr.focus.add_seen(pr.user, [(t["key"], "P2") for t in old], time.time() - 3600, time.time() - 3600)  # announced
first_seen = pr.focus.seen(pr.user)[old[2]["key"]]

r = c.post("/priorities/carry-over", headers=A, json={"step": "record"})
assert r.status_code == 200, r.text
entries = r.json()["entries"]
assert {e["key"] for e in entries} == {t["key"] for t in old}, "every to-do Focus has seen is recorded"
assert c.post("/priorities/carry-over", headers=A, json={"step": "apply", "entries": entries}).status_code == 400, \
    "apply needs the import's state file"

# the move: the import wrote the notes (with different section ids), and search now lists them under hub ids
(tmp / "notes" / ".import-state.json").write_text(json.dumps({
    "1000001_A": {"note_id": "n_20261201_aaaaaa", "signature": "", "modified": 0},
    "1000001_B": {"note_id": "n_20261202_bbbbbb", "signature": "", "modified": 0}}), encoding="utf-8")
new = [todo("hub:n_20261201_aaaaaa", "goals~1", "Send the egress IP to the vendor"),
       todo("hub:n_20261201_aaaaaa", "goals~1", "Book the design review"),
       todo("hub:n_20261202_bbbbbb", "to-dos~1", "Renew the certificate")]  # "Untouched item" was ticked meanwhile
listed["now"] = new
time.sleep(0.01)
pr.focus.add_seen(pr.user, [(t["key"], "P2") for t in new], time.time(), None)  # the watcher saw them as new
assert c.post("/priorities/carry-over", headers={**A, "X-Written-By": "claude"},
              json={"step": "record"}).status_code == 403, "not through Claude"

dry = c.post("/priorities/carry-over", headers=A, json={"step": "apply", "entries": entries, "dry_run": True}).json()
assert dry["matched"] == 3 and dry["moved"] == {"state": 0, "seen": 0, "notes": 0}, dry
assert pr.focus.states(pr.user).get(new[0]["key"]) is None, "a dry run changes nothing"

r = c.post("/priorities/carry-over", headers=A, json={"step": "apply", "entries": entries}).json()
assert r["matched"] == 3 and r["moved"] == {"state": 2, "seen": 3, "notes": 1}, r
assert [u["text"] for u in r["unmatched"]] == ["Untouched item"], r
states = pr.focus.states(pr.user)
assert states[new[0]["key"]]["pinned"] == 1 and states[new[0]["key"]]["band"] == "P1", "pin and band carried over"
assert states[new[1]["key"]]["done"] == 1, "done carried over"
assert old[0]["key"] not in states and old[1]["key"] not in states
assert pr.focus.seen(pr.user)[new[2]["key"]] == first_seen, "first seen stays the original (not announced again)"
notes = c.get("/priorities/notes", headers=A, params={"key": new[2]["key"]}).json()
assert notes["total"] == 1 and notes["notes"][0]["text"] == "Asked the vendor", notes
items = {i["key"]: i for i in c.get("/priorities", headers=A, params={"show": "all"}).json()["items"]}
assert items[new[0]["key"]]["pinned"], "the Focus list shows the moved state"

# applying again changes nothing; bad entries are refused
again = c.post("/priorities/carry-over", headers=A, json={"step": "apply", "entries": entries}).json()
assert again["moved"] == {"state": 0, "seen": 0, "notes": 0}, again
assert c.post("/priorities/carry-over", headers=A, json={"step": "apply", "entries": [{"key": "mail:x"}]}).status_code == 400
assert c.post("/priorities/carry-over", headers=A, json={"step": "other"}).status_code == 400
log = [e for e in c.get("/changes", headers=A).json()["changes"] if e["action"] == "focus.carry_over"]
assert len(log) == 2, log
print("ALL FOCUS CARRY-OVER CHECKS PASSED")
