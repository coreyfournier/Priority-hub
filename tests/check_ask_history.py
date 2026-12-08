import json, sys, tempfile, time
from datetime import date
from pathlib import Path
from starlette.testclient import TestClient
from notesearch.hub.app import Publisher, build_app
from notesearch.hub.ask import Ask
from notesearch.hub.notes import NoteStore
from notesearch.hub.store import HubDB
from zoneinfo import ZoneInfo

tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
pub = Publisher(db, None, tmp / "pub"); pub.notes = NoteStore(tmp / "notes", ZoneInfo("America/Chicago"), on_change=pub.notes_changed)
ask = Ask(db, db.settings, "http://x", "", "http://x", "a" * 40, None, today=lambda: date(2026, 12, 5))
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40, ask=ask)); A = {"Authorization": "Bearer " + "a" * 40}
rows = [("a1", "", "Who handles Issue 3?", "Sam Rivera handles it [S1].", "msg:item:c1"),
        ("a2", "a1", "By when?", "Next week.", "msg:item:c1"),
        ("a3", "", "What first today?", "The ledger transfers.", "focus"),
        ("a4", "", "Bursting transfers?", "Repeated transfers within 2 seconds.", "")]
for i, (id_, parent, q, ans, scope) in enumerate(rows):
    db.conn.execute("INSERT INTO asks (id, user_id, parent_id, question, status, answer, created, scope) VALUES (?, 1, ?, ?, 'done', ?, ?, ?)",
                    (id_, parent, q, ans, 1000 + i, scope))
db.conn.commit()
r = c.get("/ask", headers=A).json()
assert [a["id"] for a in r["asks"]] == ["a4", "a3", "a2"] and r["total"] == 3, r   # conversation ends, newest first
assert r["asks"][0]["preview"].startswith("Repeated transfers"), r["asks"][0]
r = c.get("/ask", headers=A, params={"q": "rivera"}).json()
assert [a["id"] for a in r["asks"]] == ["a1"] and r["total"] == 1, r                 # search reaches answers and earlier questions
r = c.get("/ask", headers=A, params={"q": "transfers"}).json()
assert set(a["id"] for a in r["asks"]) == {"a3", "a4"}, r
r = c.get("/ask", headers=A, params={"scope": "focus"}).json()
assert [a["id"] for a in r["asks"]] == ["a3"], r
r = c.get("/ask", headers=A, params={"limit": 1, "offset": 1}).json()
assert [a["id"] for a in r["asks"]] == ["a3"] and r["total"] == 3, r                  # paging
assert c.get("/ask", headers=A, params={"limit": "x"}).status_code == 400
print("history ok")
# storage on the hub
import os
os.environ["HUB_DATA_DIR"] = str(tmp); os.environ["HUB_OUT_DIR"] = str(tmp / "pub")
assert c.get("/admin/storage", headers=A).json() == {}, "nothing measured yet"
m = c.get("/admin/storage", headers=A, params={"measure": "1"}).json()
folder = next(iter(m["folders"].values()))
hubdb = next(d for d in folder["databases"] if d["name"] == "hub.db")
asks = next(t for t in hubdb["tables"] if t["name"] == "asks")
assert asks["rows"] == 4, asks
assert c.get("/admin/storage", headers=A).json()["measured"] == m["measured"], "the last measurement is shown without measuring"
print("ALL HISTORY + STORAGE TESTS PASSED")
