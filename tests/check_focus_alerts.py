"""Focus alerts go out when messages arrive: the check runs once a batch has come in (not at its next round), one alert
for the batch, without the messages' text unless asked for, and again later when it couldn't be sent."""
import tempfile
import threading
import time
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient

from notesearch.hub import app as hub_app
from notesearch.hub.app import Publisher, build_app, focus_watch
from notesearch.hub.events import Events
from notesearch.hub.notes import NoteStore
from notesearch.hub.priority import Priorities
from notesearch.hub.store import HubDB

tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
pub = Publisher(db, None, tmp / "pub")
pub.notes = NoteStore(tmp / "notes", ZoneInfo("UTC"), on_change=pub.notes_changed)
pr = Priorities(db, db.settings, "", "", "", "", ["Jordan Lee"], today=lambda: date.today())
pr._todos = lambda days=None: []
pr._steps = lambda: []
pr._review_activity = lambda: []
events = Events()
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40, priorities=pr, events=events))
A, I = {"Authorization": "Bearer " + "a" * 40}, {"Authorization": "Bearer " + "i" * 40}
sent, down = [], [False]


def fake(url, title, text, click=""):
    if down[0]:
        raise ConnectionError("no route")
    sent.append((url, title, text, time.monotonic()))


hub_app.send_notification = fake
hub_app.FOCUS_SETTLE = 0.4
hub_app.settle.__defaults__ = (0.4, 3)


def wait_for(n, secs=6):
    end = time.monotonic() + secs
    while len(sent) < n and time.monotonic() < end:
        time.sleep(0.05)
    time.sleep(0.6)  # and nothing more than that
    return len(sent)


def post(i, text):
    now = time.time()
    r = c.post("/ingest/v1/items", headers=I, json={"connector": "mail", "items": [{
        "id": f"m{i}", "kind": "email", "title": f"Contract {i}", "body": text, "format": "text", "people": ["Priya Shah"],
        "occurred": now, "modified": now}]})
    assert r.status_code == 200 and r.json()["added"] == 1, r.text


assert c.put("/admin/connectors/mail", headers=A, json={"type": "graph"}).status_code == 200
assert c.patch("/admin/settings", headers=A, json={"notify_webhook": "https://ntfy.example.com/t", "focus_notify": ["P1", "P2", "P3", "P4"]}).status_code == 200
post(0, "Hi Jordan, could you please review the old contract?")
assert pr.check_new() == [], "the first check only records what's there"
threading.Thread(target=focus_watch, args=(lambda: [(pr, db.settings)], events.arrived, 3600, 0), daemon=True).start()
time.sleep(0.5)
assert sent == [], "nothing new, nothing sent"

# two batches close together: one alert, seconds later although the next round is an hour away, with no message text
t = time.monotonic()
post(1, "Hi Jordan, can you please approve the secret merger plan by today? It is urgent.")
time.sleep(0.2)
post(2, "Jordan, please send me the pelican figures ASAP, we are blocked.")
assert wait_for(1) == 1, sent
url, title, text, at = sent[0]
assert at - t < 4 and title == "2 new in Focus" and "an email" in text, sent
assert "Contract" not in text and "Priya" not in text and "merger" not in text, text

# with titles, when asked for
for bad in ("yes", 1):
    assert c.patch("/admin/settings", headers=A, json={"focus_notify_details": bad}).status_code == 400
assert c.patch("/admin/settings", headers=A, json={"focus_notify_details": True}).status_code == 200
post(3, "Hi Jordan, could you please look at this today?")
assert wait_for(2) == 2 and "Contract 3" in sent[1][2], sent

# the address can't be reached: told with the next check, once
down[0] = True
post(4, "Hi Jordan, can you please sign this today?")
wait_for(3, 2)
assert len(sent) == 2
down[0] = False
post(5, "Hi Jordan, can you please confirm the date today?")
assert wait_for(3) == 3 and "Contract 4" in sent[2][2] and "Contract 5" in sent[2][2], sent
post(6, "Minutes attached, no action needed.")
assert wait_for(4, 2) == 3, "not said again, and an ordinary message says nothing"

# what an open page needs for its desktop alert
r = c.get("/priorities/new", headers=A, params={"since": 0}).json()
assert r["details"] is True and set(r["notify"]) == {"P1", "P2", "P3", "P4"} and len(r["items"]) >= 5, r
# PR activity goes to the same address, by the same choice
from types import SimpleNamespace  # noqa: E402

from notesearch.hub import review  # noqa: E402

posts = []


class Client:
    def __init__(self, **kw): pass
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def post(self, url, **kw): posts.append(str(kw))


review.httpx = SimpleNamespace(Client=Client, HTTPError=Exception)
for on in (False, True):
    me = SimpleNamespace(settings_fn=lambda: {"notify_webhook": "https://ntfy.example.com/t", "focus_notify_details": on})
    review.Reviews._notify(me, {"title": "Ledger rewrite"}, [{"kind": "reply", "author": "Sam Rivera", "body": "why this lock?"}])
assert not any(w in posts[0] for w in ("Ledger", "Sam", "lock")) and all(w in posts[1] for w in ("Ledger", "Sam", "lock")), posts
print("ALL FOCUS ALERT CHECKS PASSED")
