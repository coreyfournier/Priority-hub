"""AI spending by person and month: the monthly report, many people recording at once, and background enrichment
charged to the owner of each document."""
import sqlite3
import tempfile
import threading
from datetime import date
from pathlib import Path

from notesearch.repos.notes_snapshot import SqliteNotesSnapshot
from types import SimpleNamespace

from starlette.testclient import TestClient

from notesearch import users
from notesearch.enrich import ollama as o
from notesearch.enrich.api import build_app
from notesearch.enrich.db import EnrichDB
from notesearch.enrich.enrichers import Enricher, Input, Result
from notesearch.enrich.worker import Worker, owners

n_ok = 0


def ok(cond, what, detail=""):
    global n_ok
    assert cond, f"{what}: {detail}"
    n_ok += 1
    print("ok", what)


tmp = Path(tempfile.mkdtemp())
edb = EnrichDB(tmp / "enrich.db")
edb.update_cloud_settings({"prices": {"model-a": [1.0, 2.0], "model-b": [10.0, 20.0]}})

# ------------------------------------------------------------------ 1. many people at once: nothing lost

N_THREADS, CALLS = 8, 250


def spend(user):
    for i in range(CALLS):  # 1000 tokens in, 500 out on model-a: $0.002 a call
        edb.record_usage("2026-12-03", "cloud", "model-a", "ask" if i % 2 else "summaries", 1000, 500, user)


threads = [threading.Thread(target=spend, args=(u,)) for u in (1, 2, 3, 0, 1, 2, 3, 0)]
for t in threads:
    t.start()
for t in threads:
    t.join()
rows = edb.usage_by_month("2026-12-01")
total = sum(r["requests"] for r in rows)
ok(total == N_THREADS * CALLS, "every call from 8 threads at once is counted", total)
ok(abs(sum(r["cost_usd"] for r in rows) - N_THREADS * CALLS * 0.002) < 1e-6, "and the cost adds up exactly")
by_user = {}
for r in rows:
    by_user[r["user_id"]] = by_user.get(r["user_id"], 0) + r["requests"]
ok(by_user == {0: 500, 1: 500, 2: 500, 3: 500}, "each person's calls are theirs", by_user)

# ------------------------------------------------------------------ 2. by month

edb.record_usage("2026-11-30", "cloud", "model-b", "ask", 1000, 1000, 1)   # $0.03, November
edb.record_usage("2026-10-15", "cloud", "model-a", "ask", 1000, 0, 2)      # $0.001, October
edb.record_usage("2025-10-15", "cloud", "model-a", "ask", 1000, 0, 2)      # over a year ago
app = build_app(edb, SimpleNamespace(), "t" * 40, [], today=lambda: date(2026, 12, 9))
api = TestClient(app)
auth = {"Authorization": "Bearer " + "t" * 40}
r = api.get("/cloud/monthly", headers=auth).json()
months = [m["month"] for m in r["months"]]
ok(months == ["2026-12", "2026-11", "2026-10"], "months, newest first, last 12 only", months)
dec = r["months"][0]
ok(abs(dec["cost_usd"] - 4.0) < 1e-6 and dec["requests"] == 2000, "the month as a whole", dec["cost_usd"])
ok({p["user_id"] for p in dec["people"]} == {0, 1, 2, 3},
   "everyone who spent that month")
p1 = next(p for p in dec["people"] if p["user_id"] == 1)
ok(abs(p1["cost_usd"] - 1.0) < 1e-6 and p1["input_tokens"] == 500_000 and p1["output_tokens"] == 250_000,
   "a person's month", p1)
ok({g["name"] for g in p1["by_operation"]} == {"ask", "summaries"} and p1["by_model"][0]["name"] == "model-a",
   "a person's operations and models")
nov = r["months"][1]
ok(len(nov["people"]) == 1 and nov["people"][0]["user_id"] == 1 and abs(nov["cost_usd"] - 0.03) < 1e-9,
   "November is only November", nov)
ok([m["month"] for m in api.get("/cloud/monthly?months=1", headers=auth).json()["months"]] == ["2026-12"],
   "?months=1 is this month")
ok(api.get("/cloud/monthly?months=x", headers=auth).status_code == 400, "a bad months is refused")
ok(api.get("/cloud/monthly").status_code == 401, "it needs the admin token")

# ------------------------------------------------------------------ 3. background work is charged to the owner

snap = sqlite3.connect(":memory:")
snap.executescript("""
CREATE TABLE documents (doc_id TEXT, user_id INTEGER, attachments TEXT);
CREATE TABLE sections (section_id TEXT, user_id INTEGER);
INSERT INTO documents VALUES ('d1', 1, '{"a": {"md5": "img1", "type": "image"}}'),
                             ('u2.d2', 2, '{"b": {"md5": "img2", "type": "image"}, "c": {"md5": "img1"}}'),
                             ('u3.d3', 3, 'not json');
INSERT INTO sections VALUES ('d1#1', 1), ('u2.d2#1', 2), ('u2.d2#2', 2);
""")
own = owners(SqliteNotesSnapshot.on(snap))
ok(own["d1"] == 1 and own["u2.d2"] == 2 and own["d1#1"] == 1 and own["u2.d2#2"] == 2, "documents and sections")
ok(own["img1"] == 1 and own["img2"] == 2, "an image is its first document's owner's")
ok(own["u3.d3"] == 3, "a document with an unreadable attachment list is still its owner's")

seen = []


class Fake(Enricher):
    name = "fake"
    batch = 3

    def process_batch(self, items, settings):
        seen.append((o.CURRENT_USER.get(), [i.key for i in items]))
        return [Result("done") for _ in items]


class FakeDB:
    def settings(self, name):
        return {"enabled": True}

    def save(self, *a):
        pass


w = Worker.__new__(Worker)
w.edb, w.status, w._dirty = FakeDB(), {"fake": {}}, False
w._owners = {"a": 1, "b": 1, "c": 2, "d": 2, "e": 2, "f": 2, "g": 1}
todo = [(Input(k, k, {}), "fp") for k in ("a", "b", "c", "d", "e", "f", "g", "https://x.example/")]
w._run_slice("fake", Fake(), todo)
ok(seen == [(1, ["a", "b"]), (2, ["c", "d", "e"]), (2, ["f"]), (1, ["g"]), (0, ["https://x.example/"])],
   "each batch is one person's, under that person; not one person's: everyone (0)", seen)
ok(o.CURRENT_USER.get() == 0, "the person is reset after the work")

print(f"all good ({n_ok} checks)")
