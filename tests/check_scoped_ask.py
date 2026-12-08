import json, sys, tempfile, threading, time
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from starlette.testclient import TestClient
from notesearch.hub.app import Publisher, build_app
from notesearch.hub.ask import Ask
from notesearch.hub.notes import NoteStore
from notesearch.hub.store import HubDB
from zoneinfo import ZoneInfo

script, prompts = [], []
class Fake(BaseHTTPRequestHandler):
    def _j(self, o):
        d = json.dumps(o).encode(); self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(d))); self.end_headers(); self.wfile.write(d)
    def do_GET(self):
        if urlsplit(self.path).path == "/api/v1/todos":
            return self._j({"items": [{"date": "2026-12-04", "text": "Write the transfer issue write-up", "title": "Daily 12/4/26", "heading": "Priya",
                                       "note_id": "n1", "section_id": "n1/s1"}], "todos": [{"title": "Renew passport", "due": "2026-12-20"}]})
        self._j({"error": "unexpected"})
    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"]))); prompts.append(b)
        self._j({"text": json.dumps(script.pop(0))})
    def log_message(self, *a): pass
srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake); threading.Thread(target=srv.serve_forever, daemon=True).start()
F = f"http://127.0.0.1:{srv.server_port}"

class FakePriorities:
    def list(self, show="open", bands=None, days=None, kinds=None, limit=None):
        return {"items": [
            {"key": "item:c1", "kind": "chat", "band": "P1", "title": "App V2 next-day transfers", "detail": "From Chris Park", "date": "2026-12-03",
             "due": "2026-12-03", "reasons": ["overdue 2d", "someone is waiting on you"], "pinned": False, "note_id": "", "section_id": "", "url": "https://teams/c1", "extra": {}},
            {"key": "todo:x", "kind": "todo", "band": "P3", "title": "Update the runbook", "detail": "Daily 12/1", "date": "2026-12-01",
             "due": None, "reasons": [], "pinned": True, "note_id": "n2", "section_id": "n2/s0", "url": "", "extra": {}}][:limit]}
    def context(self, key):
        assert key == "item:c1"
        return {"kind": "chat", "title": "App V2 (2026-12-03)", "container": "Teams chat", "occurred": 1796400000.0, "url": "https://teams/c1",
                "people": ["Chris Park", "Jordan Lee"], "earlier": 0, "summary": None,
                "lines": [{"time": "09:05", "who": "Jordan Lee", "mine": True, "waiting": False, "tagged": False, "text": "Looking"},
                          {"time": "09:10", "who": "Chris Park", "mine": False, "waiting": True, "tagged": True, "text": "Jordan can you confirm the ledger fix date?"}]}
    def next_steps(self, days, mine_only=False):
        return {"items": [{"date": "2026-12-03", "text": "Run the transfer-limit report", "owner": "Jordan", "due": None, "meeting": "Transfer sync",
                           "note_id": "zoom:1", "done": False}, {"text": "done one", "done": True, "date": "x", "owner": "Jordan", "meeting": "m", "note_id": "z"}]}

tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
pub = Publisher(db, None, tmp / "pub"); pub.notes = NoteStore(tmp / "notes", ZoneInfo("Europe/London"), on_change=pub.notes_changed)
ask = Ask(db, db.settings, F, "", F, "a" * 40, FakePriorities(), today=lambda: date(2026, 12, 5))
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40, ask=ask)); A = {"Authorization": "Bearer " + "a" * 40}
def wait(i):
    for _ in range(100):
        t = c.get(f"/ask/{i}", headers=A).json()["thread"]
        if t[-1]["status"] != "running":
            return t
        time.sleep(0.05)
    raise AssertionError("still running")

# Focus
script[:] = [{"tool": "focus_item", "args": {"n": "Q1"}}, {"answer": "Do Q1 first: Chris is waiting on a date [S1]."}]
a = c.post("/ask", headers=A, json={"question": "What first?", "scope": "focus"}).json()
q = wait(a["id"])[-1]
assert q["status"] == "done" and q["scope"] == "focus", q
s0 = prompts[0]["system"]
assert "focus_item" in s0 and "Q1 [P1] App V2 next-day transfers (chat: From Chris Park) due 2026-12-03" in s0 and "Q2 [P3]" in s0 and "| pinned" in s0, s0[-700:]
assert "* 09:10 Chris Park: Jordan can you confirm the ledger fix date?" in prompts[1]["prompt"], prompts[1]["prompt"][-600:]
assert q["sources"]["S1"]["type"] == "focus" and q["sources"]["S1"]["url"] == "https://teams/c1"
print("focus ok")
# To-dos
script[:] = [{"answer": "T1 is overdue."}]
b = c.post("/ask", headers=A, json={"question": "What's overdue?", "scope": "todos"}).json()
wait(b["id"])
s1 = prompts[-1]["system"]
assert "T1 2026-12-04 [ ] Write the transfer issue write-up | in Daily 12/4/26 › Priya" in s1 and "Renew passport (due 2026-12-20)" in s1, s1[-800:]
assert "next step: Run the transfer-limit report" in s1 and "done one" not in s1 and "focus_item" not in s1
# follow-up keeps the scope; history by scope; bad scope refused
script[:] = [{"answer": "ok"}]
f = c.post("/ask", headers=A, json={"question": "and next week?", "parent_id": b["id"]}).json(); t = wait(f["id"])
assert t[-1]["scope"] == "todos" and "Write the transfer issue" in prompts[-1]["system"]
assert [x["id"] for x in c.get("/ask", headers=A, params={"scope": "todos"}).json()["asks"]] == [f["id"]]
assert [x["id"] for x in c.get("/ask", headers=A, params={"scope": "focus"}).json()["asks"]] == [a["id"]]
assert c.post("/ask", headers=A, json={"question": "x", "scope": "everything"}).status_code == 400
# one message: the conversation is in the brief, with the messages since your last reply and tags marked
script[:] = [{"answer": "Chris needs the ledger fix date [S1]."}]
m = c.post("/ask", headers=A, json={"question": "What do they need from me?", "scope": "msg:item:c1"}).json()
t = wait(m["id"])
sm = prompts[-1]["system"]
assert t[-1]["status"] == "done" and t[-1]["scope"] == "msg:item:c1", t[-1]
assert "Teams chat: App V2 (2026-12-03)" in sm and "  09:05 You: Looking" in sm and "* 09:10 Chris Park [tags you]: Jordan can you confirm" in sm, sm[-600:]
assert [x["id"] for x in c.get("/ask", headers=A, params={"scope": "msg:item:c1"}).json()["asks"]] == [m["id"]]
assert t[-1]["sources"] == {"S1": {"type": "message", "title": "App V2 (2026-12-03)", "url": "https://teams/c1", "date": ""}}, t[-1]["sources"]
assert c.post("/ask", headers=A, json={"question": "x", "scope": "msg:../etc"}).status_code == 400
# one Focus item: a suggestion of how to get it done, with the item in the brief as S1
script[:] = [{"tool": "read_note", "args": {"note_id": "n2"}}, {"answer": "Next step: open the runbook and list what changed [S1]."}]
k = c.post("/ask", headers=A, json={"question": "How do I get this done?", "scope": "task:todo:x"}).json()
t = wait(k["id"])
st = prompts[-1]["system"]
assert t[-1]["status"] == "done" and t[-1]["scope"] == "task:todo:x", t[-1]
assert "one item in the user's Focus list" in st and "[S1] [P3] Update the runbook" in st and "note_id n2 | section_id n2/s0" in st, st[-700:]
assert "focus_item" not in st and "App V2" not in st  # only this item, not the list
assert t[-1]["sources"]["S1"]["type"] == "focus" and t[-1]["sources"]["S1"]["note_id"] == "n2", t[-1]["sources"]
assert [x["id"] for x in c.get("/ask", headers=A, params={"scope": "task:todo:x"}).json()["asks"]] == [k["id"]]
# a chat item: its conversation and link are in the brief
script[:] = [{"answer": "Reply to Chris with the date [S1]."}]
k2 = c.post("/ask", headers=A, json={"question": "How do I get this done?", "scope": "task:item:c1"}).json(); wait(k2["id"])
st = prompts[-1]["system"]
assert "link: https://teams/c1" in st and "* 09:10 Chris Park: Jordan can you confirm" in st, st[-700:]
# an item no longer in Focus fails with a clear message
script[:] = [{"answer": "x"}]
g = c.post("/ask", headers=A, json={"question": "How?", "scope": "task:todo:gone"}).json(); t = wait(g["id"])
assert t[-1]["status"] == "failed" and "no longer in Focus" in t[-1]["error"], t[-1]
script.clear()
print("task ok")
print("ALL SCOPED ASK TESTS PASSED")
