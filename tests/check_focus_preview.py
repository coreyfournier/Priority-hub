import json, sys, tempfile, threading
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from starlette.testclient import TestClient
from notesearch.hub.app import Publisher, build_app
from notesearch.hub.notes import NoteStore
from notesearch.hub.priority import Priorities
from notesearch.hub.store import HubDB, clean_item
from zoneinfo import ZoneInfo

calls = []
class Fake(BaseHTTPRequestHandler):
    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"]))); calls.append(b)
        data = json.dumps({"text": json.dumps({"summary": "Chris needs the ledger next-day transfer gap closed.", "ask": "Confirm the fix date", "due": "2026-12-07"})}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def log_message(self, *a): pass
srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake); threading.Thread(target=srv.serve_forever, daemon=True).start()
F = f"http://127.0.0.1:{srv.server_port}"
tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
pub = Publisher(db, None, tmp / "pub"); pub.notes = NoteStore(tmp / "notes", ZoneInfo("America/Chicago"), on_change=pub.notes_changed)
pr = Priorities(db, db.settings, F, "", F, "a" * 40, ["Jordan Lee", "Jordan"], today=lambda: date(2026, 12, 5))
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40, priorities=pr))
A = {"Authorization": "Bearer " + "a" * 40}
db.save_connector("teams", {"type": "push"})
body = "\n".join(["09:01 Chris Park: Morning", "09:02 Jordan Lee: hi", "09:10 Chris Park: Can you confirm when the",
                  "the ledger next-day transfers gap is closed?", "09:11 Chris Park: compliance is asking"])
db.upsert("teams", [clean_item({"id": "chat1|2026-12-03", "kind": "chat", "title": "App V2 (2026-12-03)", "body": body,
                                "url": "https://teams.example/chat1", "container": "Teams chat", "people": ["Chris Park"],
                                "occurred": "2026-12-03T15:01:00Z"})])
item_id = db.conn.execute("SELECT item_id FROM items").fetchone()[0]
key = f"item:{item_id}"
ctx = c.get("/priorities/context", params={"key": key}, headers=A).json()
assert [(l["who"], l["mine"], l["waiting"]) for l in ctx["lines"]] == [
    ("Chris Park", False, False), ("Jordan Lee", True, False), ("Chris Park", False, True), ("Chris Park", False, True)], ctx["lines"]
assert ctx["lines"][2]["text"].endswith("gap is closed?") and ctx["summary"] is None and ctx["url"].startswith("https://teams")
r = c.post("/priorities/summary", json={"key": key}, headers=A).json()
assert r["ask"] == "Confirm the fix date" and r["due"] == "2026-12-07", r
assert "Jordan" in calls[0]["prompt"] and "(me)" in calls[0]["prompt"] and calls[0]["purpose"] == "priority"
c.post("/priorities/summary", json={"key": key}, headers=A)
assert len(calls) == 1, "cached"
assert c.get("/priorities/context", params={"key": key}, headers=A).json()["summary"]["ask"] == "Confirm the fix date"
assert c.get("/priorities/context", params={"key": "item:nope"}, headers=A).status_code == 404
assert c.get("/priorities/context", params={"key": "todo:x"}, headers=A).status_code == 404
print("ALL FOCUS PREVIEW TESTS PASSED")
