"""Chat summaries on Today: the first reads the day's chats so far; an update reads the earlier summary and only the
messages received since (late arrivals included), and keeps what changed (a decision replaced); nothing new costs no
model call; failures are kept with their reason."""
import json
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient

from notesearch.hub.app import Publisher, build_app
from notesearch.hub.digest import Digests, _messages
from notesearch.hub.notes import NoteStore
from notesearch.hub.store import HubDB, clean_item

n_ok = 0


def ok(cond, what, detail=""):
    global n_ok
    assert cond, f"{what}: {detail}"
    n_ok += 1
    print("ok", what)


calls, replies = [], []


class Fake(BaseHTTPRequestHandler):
    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        calls.append(b)
        out = replies.pop(0)
        if isinstance(out, int):
            d = json.dumps({"error": f"HTTP {out} from the model"}).encode()
            self.send_response(out)
        else:
            d = json.dumps({"text": json.dumps(out)}).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(d)))
        self.end_headers(); self.wfile.write(d)

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=srv.serve_forever, daemon=True).start()
F = f"http://127.0.0.1:{srv.server_port}"
TZ = ZoneInfo("Europe/London")
DAY = datetime.now(TZ).date().isoformat()
tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
db.save_connector("teams-agent", {"type": "push"})
db.update_settings({"ask_model": "model-ask", "my_names": ["Jordan Lee"]})


def chat(cid, name, lines, container="Teams chat"):
    db.upsert("teams-agent", [clean_item({"id": f"{cid}|{DAY}", "kind": "chat", "title": f"{name} ({DAY})", "body": "\n".join(lines),
                                         "people": ["Jordan Lee", "Sam Rivera"], "container": container,
                                         "occurred": f"{DAY}T08:00:00+00:00"})])


ok(_messages("08:00 A: one\n  card line\n08:05 B: two\n\n") == ["08:00 A: one\n  card line", "08:05 B: two"], "messages keep their card lines")

dg = Digests(db, lambda: db.settings(1), F, "a" * 40, TZ)
pub = Publisher(db, None, tmp / "pub"); pub.notes = NoteStore(tmp / "notes", TZ, on_change=pub.notes_changed)
from types import SimpleNamespace
svc = SimpleNamespace(notes=pub.notes, reviews=None, priorities=None, ask=None, day=None, metrics=None, documents=None, digests=dg)
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40, for_user=lambda u: svc))
A = {"Authorization": "Bearer " + "a" * 40}


def run(fresh=False):
    calls.clear()
    r = c.post(f"/day/{DAY}/digest", headers=A, json={"fresh": fresh})
    assert r.status_code == 201, r.text
    i = r.json()["id"]
    for _ in range(200):
        d = dg.get(i)
        if d["status"] != "running":
            return d
        time.sleep(0.05)
    raise AssertionError("still running")


ok(c.get(f"/day/{DAY}/digests", headers=A).json() == {"digests": []}, "none yet")

# first: every message so far, each chat labelled; your own lines marked
chat("pod", "Ledger Pod", ["08:10 Sam Rivera: proposal: ship the export on Friday",
                           "08:20 Jordan Lee: agreed, Friday it is"])
chat("dm", "Chat with Priya Shah", ["09:00 Priya Shah: can you review my PR by noon?"])
replies.append({"headline": "Export ships Friday.", "changes": [], "topics": [
    {"title": "Export release", "chats": ["C1", "C9"], "status": "new", "summary": "Agreed to ship Friday.",
     "decisions": [{"text": "Ship the export on Friday", "time": "08:20", "state": "current"}], "for_me": [], "open": []},
    {"title": "PR review", "chats": ["C2"], "status": "new", "summary": "Priya needs a review.", "decisions": [],
     "for_me": ["Review Priya's PR by noon"], "open": []}]})
d1 = run()
p1 = calls[0]
ok(d1["status"] == "done" and d1["new_messages"] == 3 and d1["prev_id"] == "" and d1["since"] == "", "first summary done", d1)
ok(p1["purpose"] == "digest" and p1["model"] == "model-ask" and p1["json"], "metered as digest on the Ask model", p1)
ok("=== C1 · Ledger Pod (chat)" in p1["prompt"] and "=== C2 · Chat with Priya Shah (chat)" in p1["prompt"], "chats labelled", p1["prompt"][:400])
ok("08:20 Jordan Lee (you): agreed" in p1["prompt"] and "Jordan Lee" in p1["system"], "your own lines marked")
ok("day's first summary" in p1["system"] and "Earlier summary" not in p1["prompt"], "first-summary instructions")
ok(d1["result"]["topics"][0]["chats"] == ["C1"], "unknown chat labels dropped", d1["result"]["topics"][0])
ok(d1["chats"]["C2"]["title"] == "Chat with Priya Shah", "labels map to chats")

# later: new messages (one changes the decision), a late message that arrived after the summary, a new channel
chat("pod", "Ledger Pod", ["08:10 Sam Rivera: proposal: ship the export on Friday",
                           "08:20 Jordan Lee: agreed, Friday it is",
                           "08:50 Sam Rivera: (late) the vendor confirmed the file format",
                           "14:05 Sam Rivera: Friday is off: the bank freeze starts Thursday, let's ship Monday",
                           "14:06 Jordan Lee: ok, Monday"])
chat("alerts", "Alerts - Example", ["13:00 Azure Monitor: Alert 'Queue Depth' was fired"], container="Teams channel")
replies.append({"headline": "Export moved to Monday.", "changes": [
    {"type": "reversed", "topic": "Export release", "text": "Friday (08:20) replaced by Monday (14:06): bank freeze"},
    {"type": "bogus", "topic": "Alerts", "text": "Queue Depth alert fired at 13:00"}], "topics": [
    {"title": "Export release", "chats": ["C1"], "status": "updated", "summary": "Now Monday.",
     "decisions": [{"text": "Ship the export on Friday", "time": "08:20", "state": "replaced", "replaced_by": "Ship Monday", "why": "bank freeze"},
                   {"text": "Ship the export on Monday", "time": "14:06", "state": "current"}], "for_me": [], "open": []},
    {"title": "PR review", "chats": ["C2"], "status": "unchanged", "summary": "Priya needs a review.", "decisions": [],
     "for_me": ["Review Priya's PR by noon"], "open": []}]})
d2 = run()
p2 = calls[0]
ok(d2["prev_id"] == d1["id"] and d2["since"] == d1["upto"] and d2["new_messages"] == 4, "update of the first", (d2["since"], d2["new_messages"]))
ok("Earlier summary (" in p2["prompt"] and "Export ships Friday." in p2["prompt"], "the earlier summary is sent")
ok("(late) the vendor confirmed" in p2["prompt"] and "14:05 Sam Rivera: Friday is off" in p2["prompt"], "late and new messages sent")
ok("proposal: ship the export on Friday" not in p2["prompt"] and "can you review my PR" not in p2["prompt"], "already-read messages not sent again")
ok("=== C1 · Ledger Pod (chat) · continued" in p2["prompt"] and "=== C3 · Alerts - Example (channel)" in p2["prompt"], "labels kept; new chat gets the next")
ok("UPDATES an earlier summary" in p2["system"], "update instructions")
ch = d2["result"]["changes"]
ok(ch[0]["type"] == "reversed" and ch[1]["type"] == "update", "changes kept, unknown type made an update", ch)
dec = d2["result"]["topics"][0]["decisions"]
ok(dec[0]["state"] == "replaced" and dec[0]["replaced_by"] == "Ship Monday" and dec[1]["state"] == "current", "replaced decision kept", dec)

# nothing new: no model call, the picture carried forward unchanged
d3 = run()
ok(not calls and d3["status"] == "done" and d3["new_messages"] == 0 and d3["result"]["changes"] == [], "nothing new: no call", calls)
ok(all(t["status"] == "unchanged" for t in d3["result"]["topics"]) and d3["result"]["headline"] == "Export moved to Monday.", "carried forward")

# start over: everything read again
replies.append({"headline": "h", "changes": [], "topics": []})
d4 = run(fresh=True)
ok(d4["prev_id"] == "" and d4["new_messages"] == 7 and "proposal: ship the export" in calls[0]["prompt"], "start over reads everything", d4["new_messages"])

# a failure is kept with its reason, and the next update builds on the last good one
chat("dm", "Chat with Priya Shah", ["09:00 Priya Shah: can you review my PR by noon?", "15:00 Priya Shah: merged, thanks"])
replies.append(400)
d5 = run()
ok(d5["status"] == "failed" and "HTTP 400" in d5["error"], "failure kept", d5)
replies.append({"headline": "h2", "changes": [], "topics": []})
d6 = run()
ok(d6["prev_id"] == d4["id"] and d6["new_messages"] == 1 and "15:00 Priya Shah: merged" in calls[0]["prompt"],
   "builds on the last good summary; what the failed one missed is read", d6)

lst = c.get(f"/day/{DAY}/digests", headers=A).json()["digests"]
ok([x["id"] for x in lst] == [d6["id"], d5["id"], d4["id"], d3["id"], d2["id"], d1["id"]] and "seen" not in lst[0], "listed newest first")
ok(c.get("/day/nonsense/digests", headers=A).status_code in (400, 404), "bad day refused")

# the web proxy lets the page reach these routes
from notesearch import web
allowed = lambda m, p: any(m == am and rx.fullmatch(p) for am, rx in web.HUB_ALLOWED)
ok(allowed("GET", f"day/{DAY}/digests") and allowed("POST", f"day/{DAY}/digest"), "routes allowed through the web proxy")
print(f"{n_ok} checks: ALL CHAT SUMMARY CHECKS PASSED")
