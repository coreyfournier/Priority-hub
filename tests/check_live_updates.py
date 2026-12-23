"""Live updates (Server-Sent Events): a change reaches only its person's open pages, says what changed and never the
data, and the page that made a change is named so it can skip it.

1. The event list on its own: per person, from any thread, a stream that pings while quiet.
2. The hub: successful changes are announced (by path), failed ones and reads are not; ingesting announces "items"
   only when something was added or changed; background work (a review, new Focus items) announces through on_change.
3. End to end through real servers: the browser's stream on the server carries the hub's events for that person
   only, and "index" when a new search snapshot is in use.
"""
import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(tempfile.mkdtemp())
for n in ("notes", "data", "published", "local", "hub-pub"):
    (ROOT / n).mkdir(parents=True)
ADMIN = "a" * 40
os.environ.update(NOTES_DIR=str(ROOT / "notes"), DATA_DIR=str(ROOT / "data"), PUBLISHED_DIR=str(ROOT / "published"),
                  LOCAL_DIR=str(ROOT / "local"), HUB_DIR=str(ROOT / "hub-pub"), ENRICH_DIR=str(ROOT / "enrich"),
                  OWNER_NAMES="Jordan Lee", TZ="Europe/London", MCP_TOKEN="m" * 40, ADMIN_TOKEN=ADMIN)

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from notesearch.hub.app import Publisher, build_app  # noqa: E402
from notesearch.hub.ask import Ask  # noqa: E402
from notesearch.hub.repositories import open_repositories  # noqa: E402
from notesearch.hub.events import Events, topic_of  # noqa: E402
from notesearch.hub.notes import NoteStore  # noqa: E402
from notesearch.hub.priority import Priorities  # noqa: E402
from notesearch.hub.review import Reviews  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402


def ok(cond, what):
    if not cond:
        print("FAILED:", what)
        sys.exit(1)
    print("ok:", what)


def drain(queue) -> list[str]:
    out = []
    while not queue.empty():
        out.append(queue.get_nowait()["topic"])
    return out


# ------------------------------------------------------------------ 1. the event list

async def part1():
    ev = Events()
    a1, a2, b = ev.subscribe(1), ev.subscribe(1), ev.subscribe(2)
    t = threading.Thread(target=ev.publish, args=(1, "focus", "page-x"))
    t.start(); t.join()
    await asyncio.sleep(0.01)
    got = a1[1].get_nowait()
    ok(got["topic"] == "focus" and got["origin"] == "page-x" and set(got) == {"topic", "origin", "at"},
       "an event from another thread arrives, naming what changed and which page did it (and nothing else)")
    ok(a2[1].qsize() == 1 and b[1].empty(), "every page of that person gets it; another person's pages don't")
    for _ in range(80):
        ev.publish(1, "items")
    await asyncio.sleep(0.01)
    ok(a1[1].qsize() == 50, "a page that stops reading holds at most 50 events")
    ev.unsubscribe(1, a1); ev.unsubscribe(1, a2); ev.unsubscribe(2, b)
    ok(ev.listeners(1) == 0 and ev.listeners(2) == 0, "closed pages are forgotten")

    stream = ev.stream(3, ping=0.05)
    ok("event: hello" in await stream.__anext__(), "a stream starts with hello (and how long to wait to reconnect)")
    ok(await stream.__anext__() == ": ping\n\n", "a quiet stream pings")
    ev.publish(3, "reviews")
    line = await stream.__anext__()
    ok(line.startswith("data: ") and json.loads(line[6:])["topic"] == "reviews", "an event goes out as data")
    await stream.aclose()
    ok(ev.listeners(3) == 0, "a closed stream unsubscribes")

asyncio.run(part1())

ok(topic_of("GET", "/notes") is None and topic_of("POST", "/notes") == "notes"
   and topic_of("PUT", "/day/2026-12-01/section") == "today" and topic_of("POST", "/priorities/state") == "focus"
   and topic_of("POST", "/priorities/notify-test") is None and topic_of("POST", "/ingest/v1/items") is None
   and topic_of("POST", "/ingest/v1/status") == "sources",
   "changes map to what they change; reads, tests and ingesting (announced by its handler) don't")

# ------------------------------------------------------------------ 2. the hub announces changes

db = HubDB(ROOT / "hub" / "hub.db")
db.conn.execute("INSERT INTO users (id, name, is_admin, created) VALUES (2, 'Priya', 0, ?)", (time.time(),))
db.conn.commit()
repos = open_repositories(ROOT / "hub" / "code.db")
services = {}


def svc(user):
    if user not in services:
        st = lambda: db.settings(user)
        n = NoteStore(ROOT / "hub" / f"notes-{user}", None)
        rv = Reviews(db, repos, st, lambda: db.connectors_with_secrets(user), "", "", "", "", user=user)
        pr = Priorities(db, st, "", "", "", "", [], rv, user=user)
        services[user] = SimpleNamespace(notes=n, reviews=rv, priorities=pr, ask=Ask(db, st, "", "", "", "", pr, user=user),
                                         day=None)
    return services[user]


events = Events()
pub = Publisher(db, None, ROOT / "hub-pub", repos, notes_for=lambda u: svc(u).notes)
hub_app = build_app(db, svc(1).notes, pub, ADMIN, "i" * 40, repos, for_user=svc, events=events)
client = TestClient(hub_app)
as1 = {"Authorization": f"Bearer {ADMIN}", "X-User-Id": "1"}
as2 = {"Authorization": f"Bearer {ADMIN}", "X-User-Id": "2"}
ingest = {"Authorization": "Bearer " + "i" * 40}


async def part2():
    q1, q2 = events.subscribe(1)[1], events.subscribe(2)[1]
    settle = lambda: asyncio.sleep(0.05)

    r = client.post("/notes", headers={**as2, "X-Client-Id": "tab-7"}, json={"title": "Plan", "body": "- [ ] call"})
    ok(r.status_code == 201, "user 2 creates a note")
    await settle()
    got = q2.get_nowait()
    ok(got["topic"] == "notes" and got["origin"] == "tab-7", "user 2's pages hear about it, with the page that did it")
    ok(q1.empty(), "user 1's pages hear nothing of user 2's note")

    client.get("/notes", headers=as1)
    ok(client.put("/notes/nope", headers=as1, json={"body": "x"}).status_code >= 400, "a change that fails")
    await settle()
    ok(q1.empty(), "reads and failed changes announce nothing")

    client.put("/admin/connectors/files", headers=as1, json={"type": "transcript_folder", "runs_on": "nas"})
    await settle(); drain(q1)
    item = {"id": "a1", "kind": "email", "title": "Budget", "body": "Can we move it?", "occurred": "2026-12-04T16:00:00Z"}
    client.post("/ingest/v1/items", headers=ingest, json={"connector": "files", "items": [item]})
    await settle()
    ok(drain(q1) == ["items"], "a new ingested item announces items")
    client.post("/ingest/v1/items", headers=ingest, json={"connector": "files", "items": [item]})
    await settle()
    ok(drain(q1) == [], "the same item again (nothing changed) announces nothing")

    svc(1).reviews.on_change = svc(1).priorities.on_change = lambda topic: events.publish(1, topic)
    rid = "r" * 12
    db.conn.execute("INSERT INTO reviews (id, user_id, pr_url, status, created) VALUES (?, 1, 'https://x/pr/1', "
                    "'running', ?)", (rid, time.time()))
    db.conn.commit()
    svc(1).reviews._update(rid, last_checked=time.time())
    svc(1).reviews._update(rid, status="done", step="done")
    await settle()
    ok(drain(q1) == ["reviews"], "a review finishing is announced; the watcher's bookkeeping isn't")
    ok(drain(q2) == [], "and only to its person")

asyncio.run(part2())

# ------------------------------------------------------------------ 3. end to end: hub and server as real servers


def free_port() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    return port


def serve(app, port):
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="auto"))
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(100):
        if srv.started:
            return srv
        time.sleep(0.05)
    raise SystemExit("server did not start")


hub_port, web_port = free_port(), free_port()
serve(hub_app, hub_port)
os.environ["HUB_URL"] = f"http://127.0.0.1:{hub_port}"

from notesearch import core, server, web  # noqa: E402

web.INDEX_CHECK_SECONDS = 0.2
snap = SimpleNamespace(id="snap-1")
core.reader.current = lambda: snap
serve(server.Auth(server.build_http_app(), "m" * 40, web_open=True, admin_token=ADMIN), web_port)
base = f"http://127.0.0.1:{web_port}/api/v1"


def listen(headers, into, stop):
    with httpx.Client(timeout=httpx.Timeout(5, read=None), trust_env=False) as c:
        with c.stream("GET", f"{base}/events", headers=headers) as r:
            into.append(("status", r.status_code, r.headers.get("content-type", ""), r.headers.get("content-encoding")))
            for line in r.iter_lines():
                if line.startswith("data: ") and '"topic"' in line:
                    into.append(json.loads(line[6:]))
                if stop.is_set():
                    return


def topics(got):
    return [e["topic"] for e in got if isinstance(e, dict)]


owner, other, stop = [], [], threading.Event()
threading.Thread(target=listen, args=({"Accept-Encoding": "gzip"}, owner, stop), daemon=True).start()
threading.Thread(target=listen, args=({"Authorization": f"Bearer {ADMIN}", "X-User-Id": "2"}, other, stop),
                 daemon=True).start()
time.sleep(1.5)  # both streams connected through to the hub
ok(owner and owner[0][1] == 200 and owner[0][2].startswith("text/event-stream") and owner[0][3] is None,
   "the page's stream is an uncompressed text/event-stream")

with httpx.Client(trust_env=False) as c:
    r = c.post(f"{base}/hub/notes", headers={"X-Client-Id": "tab-1"}, json={"title": "From the page", "body": "hi"})
ok(r.status_code == 201, "a note made through the server")
for _ in range(50):
    if "notes" in topics(owner):
        break
    time.sleep(0.1)
ev = next(e for e in owner if isinstance(e, dict) and e["topic"] == "notes")
ok(ev["origin"] == "tab-1", "the owner's page hears it, naming the page that made it (the server passes it on)")
ok("notes" not in topics(other), "user 2's page doesn't")

snap = SimpleNamespace(id="snap-2")  # the indexer published new notes
for _ in range(30):
    if "index" in topics(owner) and "index" in topics(other):
        break
    time.sleep(0.1)
ok("index" in topics(owner) and "index" in topics(other), "a new search snapshot is announced to every page")
ok(topics(owner).count("index") == 1, "once")

with httpx.Client(trust_env=False) as c:
    ok(c.get(f"{base}/events", headers={"Authorization": f"Bearer {ADMIN}"}).status_code == 400,
       "ADMIN_TOKEN without saying which user is refused")
stop.set()
print("all good")
