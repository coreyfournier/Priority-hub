"""Focus: ADO tickets assigned to you, and announcing new items (first check quiet, chosen bands, ntfy/Teams formats)."""
import json
import tempfile
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from starlette.testclient import TestClient

from notesearch.hub.app import Publisher, build_app, send_notification
from notesearch.hub.notes import NoteStore
from notesearch.hub.priority import Priorities
from notesearch.hub.store import HubDB, clean_item

T = date.today()
root = Path(tempfile.mkdtemp())
db = HubDB(root / "hub.db")
db.save_connector("ado", {"type": "push"})


def ticket(n, title, state, assigned, meta=None, days_ago=0):
    head = f"<p>Bug · {state} · Assigned to {assigned} · Tags: none</p>"
    db.upsert("ado", [clean_item({"id": str(n), "kind": "work_item", "title": f"Bug {n}: {title}", "body": head + "<p>Details</p>",
                                  "format": "html", "url": f"https://dev.azure.com/o/p/_workitems/edit/{n}", "container": "Payments",
                                  "occurred": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days_ago * 86400)),
                                  "metadata": {"state": state, "type": "Bug", **(meta or {})}})])


ticket(1, "Card reissue leaves stale data", "Active", "Jordan Lee")                               # older collector: name in the text
ticket(2, "Refund double posts", "In Review", "", {"assigned_to": "Jordan Lee", "priority": 1, "due": "2030-01-10T00:00:00Z"})
ticket(3, "Someone else's bug", "Active", "Priya Shah")
ticket(4, "Already fixed", "Closed", "Jordan Lee")
ticket(5, "Old but still mine", "Active", "Jordan Lee", days_ago=40)

pr = Priorities(db, db.settings, "", "", "", "", ["Jordan Lee"], today=lambda: T)
pr._todos = lambda: []
pr._steps = lambda: []
pr._review_activity = lambda: []
pr._requests = lambda: []
items = {i["key"]: i for i in pr.list()["items"]}
assert set(items) == {"ticket:ado:" + k for k in []} | {k for k in items if k.startswith("ticket:")} and len(items) == 3, list(items)
by_title = {i["title"].split(": ", 1)[1]: i for i in items.values()}
assert set(by_title) == {"Card reissue leaves stale data", "Refund double posts", "Old but still mine"}, by_title.keys()
hi, lo = by_title["Refund double posts"], by_title["Card reissue leaves stale data"]
print(hi["band"], hi["score"], hi["reasons"], "|", lo["band"], lo["score"], lo["reasons"])
assert "ADO priority 1" in hi["reasons"] and hi["score"] > lo["score"] and hi["due"] == "2030-01-10", hi
assert "assigned to you in Azure DevOps" in lo["reasons"] and lo["detail"] == "Bug · Active · Payments" and lo["note_id"].startswith("ado:"), lo
f = pr.list(kinds={"ticket"}, days=14)["items"]
assert {i["title"].split(": ", 1)[1] for i in f} == set(by_title), "tickets kept however old they are"
assert pr.list(kinds={"todo"})["items"] == []

# new items: the first check only records; later ones in the chosen bands are announced
sent = []
assert pr.check_new(lambda items: sent.append(items)) == [] and sent == [], "first check is quiet"
ticket(6, "Payout stuck", "Active", "", {"assigned_to": "Jordan Lee", "priority": 1})
ticket(7, "Typo on a page", "Active", "", {"assigned_to": "Jordan Lee", "priority": 4})
db.update_settings({"focus_notify": ["P1", "P2", "P3"]})
news = pr.check_new(lambda items: sent.append(items))
bands = {i["title"].split(": ", 1)[1]: i["band"] for i in pr.list()["items"]}
expected = {t for t in ("Payout stuck", "Typo on a page") if bands[t] in ("P1", "P2", "P3")}
assert {i["title"].split(": ", 1)[1] for i in news} == expected and len(sent) == (1 if expected else 0), (bands, news)
assert pr.check_new(lambda items: sent.append(items)) == [], "announced once"
since = time.time() - 60
assert {r["key"] for r in pr.new_since(since)} >= {i["key"] for i in news}
listed = {i["title"]: i for i in pr.list()["items"]}
assert all(i["first_seen"] for i in listed.values())

# the message formats: ntfy gets plain text with a title; anything else {"text"}
got = []
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        got.append((self.path, dict(self.headers), body.decode()))
        self.send_response(200); self.end_headers()
    def log_message(self, *a): pass
srv = HTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_port}"
send_notification(base + "/ntfy/topic", "New in Focus (P1)", "P1 · Bug 6: Payout stuck", "http://nas:8765/#/focus")
send_notification(base + "/teams", "New in Focus (P1)", "P1 · Bug 6: Payout stuck")
(p1, h1, b1), (p2, h2, b2) = got
assert p1 == "/ntfy/topic" and h1["Title"] == "New in Focus (P1)" and h1["Click"].endswith("#/focus") and b1 == "P1 · Bug 6: Payout stuck"
assert json.loads(b2) == {"text": "New in Focus (P1)\nP1 · Bug 6: Payout stuck"}

# settings and routes
for bad in ({"focus_notify": ["P9"]}, {"notify_webhook": "http://insecure.example"}):
    try:
        db.update_settings(bad); raise SystemExit(f"accepted {bad}")
    except ValueError:
        pass
pub = Publisher(db, None, root / "pub")
pub.notes = NoteStore(root / "notes", None)
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40, priorities=pr))
A = {"Authorization": "Bearer " + "a" * 40}
assert c.post("/priorities/notify-test", headers=A).status_code == 400, "no address yet"
r = c.get("/priorities", headers=A, params={"kinds": "ticket"}).json()
assert r["items"] and r["settings"]["focus_notify"] == ["P1", "P2", "P3"] and r["settings"]["notify_webhook_set"] is False
assert c.get("/priorities/new", headers=A, params={"since": since}).json()["items"]
print("ALL FOCUS TICKET AND NOTIFICATION CHECKS PASSED")
