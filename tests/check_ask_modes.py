"""Ask's Fast / Balanced / Deep modes and a model picked for a conversation: what each question runs with."""
import json
import tempfile
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from starlette.testclient import TestClient

from notesearch.hub.app import Publisher, build_app
from notesearch.hub.ask import Ask
from notesearch.hub.notes import NoteStore
from notesearch.hub.store import HubDB
from zoneinfo import ZoneInfo

n_ok = 0


def ok(cond, what, detail=""):
    global n_ok
    assert cond, f"{what}: {detail}"
    n_ok += 1
    print("ok", what)


calls = []


class Fake(BaseHTTPRequestHandler):
    def _j(self, o):
        b = json.dumps(o).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):  # every search finds one long result
        self._j({"results": [{"note_id": "n1", "section_id": "n1/s", "title": "Long note", "heading": "", "date": "2026-12-01",
                              "kind": "note", "people": [], "snippet": "x" * 400}]})

    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        calls.append(b)
        # keep searching until told to answer
        if "give the final answer now" in b["prompt"]:
            return self._j({"text": json.dumps({"answer": "done"})})
        self._j({"text": json.dumps({"thought": "look", "tool": "search_notes", "args": {"query": "q"}})})

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=srv.serve_forever, daemon=True).start()
F = f"http://127.0.0.1:{srv.server_port}"
tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
db.update_settings({"ask_model": "model-ask", "planner_model": "model-small", "review_model": "model-big", "ask_max_steps": 6})
pub = Publisher(db, None, tmp / "pub")
pub.notes = NoteStore(tmp / "notes", ZoneInfo("Europe/London"), on_change=pub.notes_changed)
ask = Ask(db, db.settings, F, "", F, "a" * 40, None, today=lambda: date(2026, 12, 5))
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40, ask=ask))
A = {"Authorization": "Bearer " + "a" * 40}


def run(body):
    calls.clear()
    r = c.post("/ask", headers=A, json=body)
    assert r.status_code == 201, r.text
    i = r.json()["id"]
    for _ in range(300):
        t = c.get(f"/ask/{i}", headers=A).json()["thread"]
        if t[-1]["status"] != "running":
            return t[-1], list(calls)
        time.sleep(0.05)
    raise AssertionError("still running")


modes = c.get("/ask", headers=A, params={"limit": 1}).json()["modes"]
ok(modes["fast"]["model"] == "model-small" and modes["balanced"]["model"] == "model-ask" and modes["deep"]["model"] == "model-big",
   "each mode's default model", modes)
ok(modes["balanced"]["steps"] == 6 and modes["fast"]["steps"] == 4 and modes["deep"]["steps"] == 16, "each mode's steps", modes)

a, cl = run({"question": "plain"})
ok(a["mode"] == "" and a["model"] == "model-ask" and {x["model"] for x in cl} == {"model-ask"} and cl[0]["max_tokens"] == 8000,
   "no choice: balanced on the Ask model", (a["mode"], a["model"]))
ok(len(cl) == 7, "balanced uses the step setting (6 steps, then the answer)", len(cl))

a, cl = run({"question": "quick", "mode": "fast"})
ok(a["model"] == "model-small" and len(cl) == 5 and cl[0]["max_tokens"] == 4000,
   "fast: small model, 4 steps, shorter answers", (a["model"], len(cl)))

d, cl = run({"question": "hard", "mode": "deep", "model": "model-picked"})
ok(d["model"] == "model-picked" and d["model_choice"] == "model-picked" and {x["model"] for x in cl} == {"model-picked"}
   and cl[0]["max_tokens"] == 16000 and len(cl) == 17, "deep with a picked model", (d["model"], len(cl)))

f, cl = run({"question": "and then?", "parent_id": d["id"]})
ok(f["mode"] == "deep" and f["model"] == "model-picked" and {x["model"] for x in cl} == {"model-picked"},
   "a follow-up keeps the conversation's mode and model", (f["mode"], f["model"]))

g, cl = run({"question": "quickly now", "parent_id": f["id"], "mode": "fast", "model": ""})
ok(g["mode"] == "fast" and g["model"] == "model-small" and len(cl) == 5, "a follow-up can change them", (g["mode"], g["model"]))

ok(c.post("/ask", headers=A, json={"question": "x", "mode": "turbo"}).status_code == 400, "unknown mode refused")
ok(c.post("/ask", headers=A, json={"question": "x", "model": "bad model; rm"}).status_code == 400, "bad model name refused")

print(f"{n_ok} checks: ALL ASK MODE CHECKS PASSED")
