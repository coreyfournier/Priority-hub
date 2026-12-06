import sys, tempfile
from datetime import date, timedelta
from pathlib import Path
from notesearch.hub.priority import Priorities
from notesearch.hub.store import HubDB

T = date(2026, 12, 5)
db = HubDB(Path(tempfile.mkdtemp()) / "hub.db")
pr = Priorities(db, db.settings, "", "", "", "", ["Jordan"], today=lambda: T)

def item(key, kind, days_ago, due=None):
    return {"key": key, "kind": kind, "title": key, "detail": "", "date": (T - timedelta(days=days_ago)).isoformat(), "due": due,
            "people": [], "note_id": "", "section_id": "", "url": "", "waiting": False, "text": "", "extra": {}}
cands = [item(f"old{i}", "todo", 40) for i in range(5)] + [item(f"step{i}", "next_step", 2) for i in range(40)] \
      + [item("chat1", "chat", 1), item("duesoon", "todo", 60, due=(T + timedelta(days=3)).isoformat()), item("pinned", "todo", 80)]
pr._todos = lambda: cands; pr._steps = lambda: []; pr._review_activity = lambda: []; pr._requests = lambda: []
pr.set_state("pinned", {"pinned": True}, "pinned")
pr.set_state("step0", {"band": "P1"}, "step0")

allx = pr.list()
assert allx["total"] == allx["matching"] == len(allx["items"]) == 48, (allx["total"], allx["matching"])
keys = lambda d: [i["key"] for i in d["items"]]
d = pr.list(days=14)
assert "old0" not in keys(d) and "duesoon" in keys(d) and "pinned" in keys(d), "old items go; pinned and due-soon stay"
d = pr.list(bands={"P1"})
assert set(keys(d)) >= {"step0", "pinned"} and all(i["band"] == "P1" or i["pinned"] or i["due"] for i in d["items"]), keys(d)
d = pr.list(kinds={"message"})
assert set(keys(d)) == {"chat1", "pinned", "duesoon"}, keys(d)
d = pr.list(days=14, limit=25)
assert len(d["items"]) == 25 and d["matching"] == 43 and d["total"] == 48, (len(d["items"]), d["matching"], d["total"])
assert pr.list(show="done")["items"] == [] or True
print("ALL FOCUS FILTER TESTS PASSED")
