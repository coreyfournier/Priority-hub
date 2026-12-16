"""A review Claude did outside Priority Hub, recorded through the MCP server (record_review).

1. The hub: Reviews.mark_reviewed with an outcome keeps the verdict, summary, risk, findings and notes, checks them,
   and recording the same PR again replaces the outcome on the one record.
2. The route: an outcome from Claude needs "Let Claude write notes", and is marked as by Claude.
3. The MCP tools: record_review saves it, pr_reviews and get_review show it, and nothing is posted to the PR.
"""
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(tempfile.mkdtemp())
for n in ("notes", "data", "published", "local", "hub-pub", "enrich"):
    (ROOT / n).mkdir(parents=True)
os.environ.update(NOTES_DIR=str(ROOT / "notes"), DATA_DIR=str(ROOT / "data"), PUBLISHED_DIR=str(ROOT / "published"),
                  LOCAL_DIR=str(ROOT / "local"), HUB_DIR=str(ROOT / "hub-pub"), ENRICH_DIR=str(ROOT / "enrich"),
                  OWNER_NAMES="Jordan Lee", TZ="UTC", MCP_TOKEN="m" * 40, ADMIN_TOKEN="a" * 40,
                  NOTE_STATION_USERS="", HUB_URL="http://hub.test")

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from notesearch import server  # noqa: E402
from notesearch.hub.app import Publisher, build_app  # noqa: E402
from notesearch.hub.notes import NoteStore  # noqa: E402
from notesearch.hub.review import ReviewError, Reviews  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402

ADMIN = "a" * 40
PR = "https://github.com/example/payments/pull/42"


def ok(cond, what):
    if not cond:
        print("FAILED:", what)
        sys.exit(1)
    print("ok:", what)


def fails(fn, *args, words="", **kw):
    try:
        fn(*args, **kw)
    except (ReviewError, ToolError) as e:
        return words in str(e)
    return False


# ------------------------------------------------------------------ 1. the hub

db = HubDB(ROOT / "hub" / "hub.db")
reviews = Reviews(db, None, lambda: db.settings(1), lambda: [], "", "", "", "", user=1)
heard = []
reviews.on_change = heard.append

outcome = {"by": "Claude", "verdict": "changes_requested", "summary": "Adds retries to the payout call.", "risk": "Medium",
           "notes": "Didn't run the tests.",
           "findings": [{"severity": "major", "title": "No backoff", "comment": "Retries run back to back.",
                         "file": "src/payout.py", "line": 18, "rationale": "Hammers the bank API when it's down."},
                        {"comment": "Is 5 retries enough?", "line": "ten"}]}
r = reviews.mark_reviewed(PR, "Retry payouts", "Sam Rivera", "example/payments", outcome)
res = r["result"]
ok(r["status"] == "reviewed" and r["step"] == "Claude · changes requested", f"kept as reviewed, by and verdict {r['step']}")
ok(res["external"] and res["risk"] == "medium" and res["notes"] == "Didn't run the tests.", "risk and notes kept")
ok([(f["id"], f["severity"], f["file"], f["line"]) for f in res["findings"]]
   == [("x1", "major", "src/payout.py", 18), ("x2", "minor", None, None)], f"findings checked {res['findings']}")
ok(heard == ["reviews"], "the open pages are told")
again = reviews.mark_reviewed(PR + "/", outcome={**outcome, "verdict": "approved", "findings": []})
ok(again["id"] == r["id"] and again["result"]["verdict"] == "approved" and again["step"] == "Claude · approved"
   and again["result"]["findings"] == [], "recording again replaces the outcome on the same record")
ok(reviews.mark_reviewed(PR)["result"]["verdict"] == "approved", "a plain mark afterwards keeps the outcome")
ok(fails(reviews.mark_reviewed, PR, outcome={"verdict": "lgtm"}, words="verdict"), "an unknown verdict is refused")
ok(fails(reviews.mark_reviewed, PR, outcome={"verdict": "approved", "risk": "huge"}, words="risk"), "an unknown risk")
ok(fails(reviews.mark_reviewed, PR, outcome={"verdict": "approved", "findings": [{"severity": "bad", "comment": "x"}]},
         words="severity"), "an unknown severity")
ok(fails(reviews.mark_reviewed, PR, outcome={"verdict": "approved", "findings": [{"title": "x"}]}, words="comment"),
   "a finding needs a comment")
plain = reviews.mark_reviewed("https://github.com/example/payments/pull/43")
ok(not plain["result"] and plain["step"] == "", "the Reviewed button still saves only the mark")
reviews.delete(r["id"])
reviews.delete(plain["id"])

# ------------------------------------------------------------------ 2. the route

store = NoteStore(ROOT / "hub-notes", None)
svc = SimpleNamespace(notes=store, reviews=reviews, priorities=None, ask=None, day=None)
client = TestClient(build_app(db, store, Publisher(db, store, ROOT / "hub-pub"), ADMIN, "i" * 40,
                              for_user=lambda u: svc))
me = {"Authorization": f"Bearer {ADMIN}", "X-User-Id": "1"}
claude = {**me, "X-Written-By": "claude"}
body = {"pr_url": PR, "outcome": {"verdict": "commented", "summary": "Fine."}}
got = client.post("/reviews/reviewed", headers=claude, json=body)
ok(got.status_code == 403 and "Let Claude write notes" in got.json()["error"], "off by default: Claude can't record")
ok(client.post("/reviews/reviewed", headers=claude, json={"pr_url": PR}).status_code == 200,
   "a plain mark isn't a write from Claude's notes setting")
client.patch("/admin/settings", headers=me, json={"mcp_write_notes": True})
got = client.post("/reviews/reviewed", headers=claude, json={**body, "outcome": {**body["outcome"], "by": "Someone"}})
ok(got.status_code == 200 and got.json()["result"]["by"] == "Claude", "from Claude it says Claude, whatever is sent")
ok(client.post("/reviews/reviewed", headers=me, json={"pr_url": PR, "outcome": "x"}).status_code == 400,
   "the outcome must be an object")
reviews.delete(got.json()["id"])

# ------------------------------------------------------------------ 3. the MCP tools


class Hub:
    def __init__(self, url):
        assert url == "http://hub.test", url

    def __enter__(self):
        return client

    def __exit__(self, *exc):
        return False


server._hub_client = Hub
out = server.record_review(PR, "changes_requested", "Adds retries to the payout call.", risk="high",
                           findings=outcome["findings"][:1], notes="Checked the retry loop only.", title="Retry payouts")
ok(out.startswith("Recorded: Retry payouts reviewed by Claude, changes requested, 1 finding(s)")
   and "Nothing was posted" in out, out)
rid = out.split("review_id: ")[1].split(".")[0]
listed = server.pr_reviews("reviews")
ok("reviewed (Claude · changes requested)" in listed and rid in listed, f"pr_reviews shows who and the verdict {listed}")
text = server.get_review(rid)
ok("Reviewed outside Priority Hub by Claude: changes requested" in text and "Risk: high" in text
   and "[major] No backoff (src/payout.py:18)" in text and "Notes: Checked the retry loop only." in text,
   f"get_review reads it back {text}")
ok(fails(server.record_review, PR, "maybe", "x", words="verdict"), "the hub's refusal is passed on")
client.patch("/admin/settings", headers=me, json={"mcp_write_notes": False})
ok(fails(server.record_review, PR, "approved", "x", words="turned off"), "turned off: the tool says so")
ok(reviews.get(rid)["posted"] == [], "nothing was posted to the PR")
print("all good")
