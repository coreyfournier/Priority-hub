"""A PR review's start page, and choosing its model.

1. Settings: a coding model (and its endpoint) can be set by an admin; empty means none is offered.
2. prepare(): the PR's facts (files, lines added and removed), only the rules that apply to its repository, the
   repository's own instructions, the context sources and the models to choose from. The PR is fetched once and
   reused by the summary and the start.
3. summarize(): a short summary from the quick model, made once.
4. start(model="coding"): the review, the checks of its findings and later replies run on the coding model and its
   endpoint; planning stays on the quick model. Without a coding model, choosing it is refused.
"""
import json
import sys
import tempfile
import time
from pathlib import Path

from notesearch.hub.review import ReviewError, Reviews
from notesearch.hub.store import HubDB

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


ROOT = Path(tempfile.mkdtemp())
db = HubDB(ROOT / "hub.db")
OWNER = 1
db.update_settings({"review_endpoint": "cloud", "review_model": "flash-model", "planner_model": "lite-model"}, OWNER)

PATCH = "@@ -1,2 +1,3 @@\n def pay(amount):\n-    return amount\n+    total = amount * 2\n+    return total\n"


class FakeHost:
    def __init__(self):
        self.fetches = 0

    def fetch(self, client, ref):
        self.fetches += 1
        return {"title": "Double the payment", "description": "Pays twice, for the new **bonus** flow.",
                "author": "sam-rivera", "url": "https://github.com/o/r/pull/7", "source_branch": "feature/bonus",
                "target_branch": "main", "head_commit": "abc", "state": "open", "work_items": [],
                "files": [{"path": "billing/pay.py", "status": "modified", "patch": PATCH, "additions": 2,
                           "deletions": 1},
                          {"path": "README.md", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b\n", "additions": 1,
                           "deletions": 1}],
                "discussion": [], "comments": []}

    def file_text(self, client, ref, path, commit):
        if path == "CLAUDE.md":
            return "Money is always in cents."
        if path == "billing/pay.py":
            return "def pay(amount):\n    total = amount * 2\n    return total\n"
        return ""


calls = []


def fake_llm(self, client, prompt, system, model, max_tokens, purpose, endpoint=None):
    calls.append((purpose, model, endpoint or self.settings_fn().get("review_endpoint")))
    if purpose == "review_summary":
        return json.dumps({"summary": "Doubles the amount paid.", "areas": ["billing/pay.py: the doubling"]})
    if purpose == "reviews":
        return json.dumps({"summary": "s", "risk": "high", "findings": [
            {"file": "billing/pay.py", "line": 2, "severity": "major", "title": "Pays twice",
             "comment": "This doubles every payment.", "evidence": "total = amount * 2"}]})
    if purpose == "review_verify":
        return json.dumps({"problem_exists": "yes", "reason": "line 2 doubles it"})
    return "{}"


host = FakeHost()
Reviews._host = lambda self, ref: host
Reviews._llm = fake_llm
class FakeRepositories:  # the repository list: how repository-scoped rules know the PR's repository
    def find(self, key, user):
        return {"key": key, "org": 1, "project": "", "label": "o/r", "full_name": "o/r", "version": "", "description": "", "status": ""}


rv = Reviews(db, FakeRepositories(), lambda: db.settings(OWNER), lambda: [], search_url="http://127.0.0.1:9", search_token="",
             enricher_url="http://127.0.0.1:9", admin_token="", user=OWNER)

# ------------------------------------------------------------------ 1. settings
ok([m["key"] for m in rv.model_choices()] == ["review"], "no coding model: only the review model is offered")
for bad in ("not a model!", 5):
    try:
        db.update_settings({"coding_model": bad}, OWNER)
        ok(False, f"{bad!r} refused")
    except ValueError:
        ok(True, f"{bad!r} refused")
db.conn.execute("INSERT INTO users (id, name, is_admin, created) VALUES (2, 'Priya', 0, ?)", (time.time(),))
db.conn.commit()
try:
    db.update_settings({"coding_model": "coder"}, 2)
    ok(False, "only an admin sets the coding model")
except ValueError as e:
    ok("admin" in str(e), "only an admin sets the coding model", str(e))

# ------------------------------------------------------------------ 2. prepare
rv.save_rule(None, {"name": "Money in cents", "text": "Amounts are integers in cents.", "scope": "all"})
rv.save_rule(None, {"name": "Billing owners", "text": "Billing changes need a test.", "scope": "repo:github:o/r"})
rv.save_rule(None, {"name": "Other repo only", "text": "x", "scope": "repo:github:o/other"})
p = rv.prepare("https://github.com/o/r/pull/7")
ok(p["pr"]["title"] == "Double the payment" and p["pr"]["file_count"] == 2, "the PR's facts", p["pr"])
ok((p["pr"]["additions"], p["pr"]["deletions"]) == (3, 2), "lines added and removed", p["pr"])
ok([r["name"] for r in p["rules"]] == ["Money in cents", "Billing owners"], "only the rules for this repository",
   p["rules"])
ok(p["rules"][1]["text"] == "Billing changes need a test.", "with their text")
ok(p["conventions"] == ["CLAUDE.md"], "the repository's own instructions", p["conventions"])
ok(p["sources"] == {"notes": True, "messages": True, "work": True, "code": True}, "the default context sources")
ok([m["key"] for m in p["models"]] == ["review"] and p["models"][0]["model"] == "flash-model", "the models",
   p["models"])
ok(p["earlier_review"] is None and not p["too_big"], "no earlier review; not too big")
ok(host.fetches == 1, "fetched once")

# ------------------------------------------------------------------ 3. summary
s1 = rv.summarize("https://github.com/o/r/pull/7")
s2 = rv.summarize("o/r#7")  # the same PR, written the short way
ok(s1["summary"] == "Doubles the amount paid." and s1["areas"] == ["billing/pay.py: the doubling"], "a summary", s1)
ok(s1["model"] == "lite-model" and s2 == s1, "by the quick model, made once", s2)
ok([c for c in calls if c[0] == "review_summary"] == [("review_summary", "lite-model", "cloud")], "one call", calls)
ok(host.fetches == 1, "the summary reused the prepared PR")

# ------------------------------------------------------------------ 4. start on the coding model
try:
    rv.start("o/r#7", model="coding")
    ok(False, "choosing a coding model that isn't set is refused")
except ReviewError as e:
    ok("coding model" in str(e), "choosing a coding model that isn't set is refused", str(e))
db.update_settings({"coding_model": "coder-model", "coding_endpoint": "claude"}, OWNER)
p = rv.prepare("o/r#7")
coding = next(m for m in p["models"] if m["key"] == "coding")
ok((coding["model"], coding["endpoint"], coding["default"]) == ("coder-model", "claude", False),
   "the coding model is offered, on its endpoint", coding)

calls.clear()
r = rv.start("o/r#7", focus="the doubling", sources={"notes": False, "messages": False, "work": False, "code": False},
             model="coding")
for _ in range(200):
    if rv.get(r["id"])["status"] != "running":
        break
    time.sleep(0.05)
done = rv.get(r["id"])
ok(done["status"] == "done", "the review finished", (done["status"], done.get("error")))
used = {c[0]: c[1:] for c in calls}
ok(used.get("reviews") == ("coder-model", "claude"), "the review ran on the coding model and its endpoint", calls)
ok(used.get("review_verify") == ("coder-model", "claude"), "so did checking its findings", calls)
ok(done["models"]["choice"] == "coding" and done["models"]["review"] == "coder-model", "the review records it",
   done["models"])
ok(len(done["result"]["findings"]) == 1 and done["result"]["findings"][0]["verification"]["verdict"] == "confirmed",
   "a checked finding", done["result"]["findings"])
ok(rv._model_of(r["id"]) == ("claude", "coder-model"), "later replies use it too")
db.update_settings({"coding_model": ""}, OWNER)
ok(rv._model_of(r["id"]) == ("claude", "coder-model"), "even after the setting changes")

# the default stays the review model; and the page knows about the earlier review
calls.clear()
r2 = rv.start("o/r#7", sources={"notes": False, "messages": False, "work": False, "code": False})
for _ in range(200):
    if rv.get(r2["id"])["status"] != "running":
        break
    time.sleep(0.05)
ok({c[0]: c[1:] for c in calls}.get("reviews") == ("flash-model", "cloud"), "no choice: the review model", calls)
ok(rv.prepare("o/r#7")["earlier_review"] == r2["id"], "the start page links the latest earlier review")

# the web server forwards the start page's calls to the hub
from notesearch.web import HUB_ALLOWED  # noqa: E402

allowed = lambda method, path: any(m == method and rx.fullmatch(path) for m, rx in HUB_ALLOWED)
ok(allowed("GET", "reviews/prepare") and allowed("POST", "reviews/summary") and allowed("POST", "reviews"),
   "the start page's calls are forwarded")

print(f"{checks} checks: ALL REVIEW START CHECKS PASSED")
sys.exit(0)
