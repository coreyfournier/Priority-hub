"""Sensitive content: which documents the web UI blurs until clicked.

1. Words first: a document without sensitive words is never checked; one with them is read by the model as the
   passages around the words only, and its one-line answer is read strictly (anything unclear counts as sensitive).
2. The index: a document with the words counts as sensitive ("unchecked") until the model has read its current text;
   the model's "clear" lifts it, and a change to the text puts it back until it's read again. With the check turned
   off, only the user's own marks count.
3. Your marks (kept by the hub, published with its snapshot) win over the model, can be undone, and only count on
   your own documents.
4. GET /api/v1/sensitive gives each person only their own.
"""
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
notes, data, published, local, hub_out, enrich = (ROOT / n for n in ("notes", "data", "published", "local", "hub-pub", "enrich"))
for p in (notes, data, published, local, hub_out, enrich):
    p.mkdir(parents=True)
os.environ.update(NOTES_DIR=str(notes), DATA_DIR=str(data), PUBLISHED_DIR=str(published), LOCAL_DIR=str(local),
                  HUB_DIR=str(hub_out), ENRICH_DIR=str(enrich), OWNER_NAMES="Jordan Lee", TZ="Europe/London",
                  MCP_TOKEN="m" * 40, ADMIN_TOKEN="a" * 40, NOTE_STATION_USERS="")

from starlette.testclient import TestClient  # noqa: E402

from notesearch import sensitivity  # noqa: E402
from notesearch.enrich.enrichers import Sensitivity  # noqa: E402
from notesearch.hub.app import Publisher, build_app  # noqa: E402
from notesearch.hub.store import HubDB, clean_item  # noqa: E402

ADMIN = "a" * 40


def ok(cond, what):
    if not cond:
        print("FAILED:", what)
        sys.exit(1)
    print("ok:", what)


# ------------------------------------------------------------------ 1. words, passages, the model's answer

ok(sensitivity.excerpt("Sprint plan", "We ship the search page on Friday.") == "", "no sensitive words: nothing to check")
long = "x " * 400 + "We may need a layoff in the platform team. " + "y " * 400
ex = sensitivity.excerpt("Planning", long)
ok("layoff" in ex and len(ex) < 800 and ex.startswith("…"), "only the passage around the word is read")
candid = ("Two senior engineers are not pulling their weight. People have complained to their manager, and one low "
          "performer has been reported several times while the high performers work overtime.")
ok(len(sensitivity.excerpt("Notes", candid)) > len(candid) * 0.8, "candid notes about people's work are read")
for plain in ("Our high-performance cache is ready", "Tacos at noon?", "The export performs well"):
    ok(sensitivity.excerpt("Notes", plain) == "", f"no sensitive words in {plain!r}")
ok(sensitivity.excerpt("Performance review prep", "Notes for Thursday.") == "Notes for Thursday.",
   "words in the title alone: the start of the text is read")
for answer, want in [("hr", (True, "hr", "")), ("Health.", (True, "health", "")), ("layoffs", (True, "layoffs", "")),
                     ("work", (False, "", "")), ("Work: a server alert", (False, "", "")),
                     ("The label is hr", (True, "unsure", "the check gave no clear answer")),
                     ("OK", (False, "", "")), ("ok - nothing here", (False, "", "")),
                     ("SENSITIVE hr: a performance plan for a team member", (True, "hr", "a performance plan for a team member")),
                     ("SENSITIVE layoff: planned job cuts", (True, "layoffs", "planned job cuts")),
                     ("Sensitive: unclear", (True, "unsure", "unclear")),
                     ("SENSITIVE: Criticism of leadership and employee performance issues.",
                      (True, "hr", "Criticism of leadership and employee performance issues.")),
                     ("SENSITIVE: planned job cuts in the platform team", (True, "layoffs", "planned job cuts in the platform team")),
                     ("I think this might be about pay", (True, "unsure", "the check gave no clear answer")),
                     ("", (True, "unsure", "the check gave no clear answer"))]:
    ok(sensitivity.verdict(answer) == want, f"the answer {answer!r} reads as {want}")

# ------------------------------------------------------------------ the hub: items, two people

db = HubDB(ROOT / "hub" / "hub.db")
db.conn.execute("INSERT INTO users (id, name, is_admin, created) VALUES (2, 'Priya', 0, ?)", (time.time(),))
db.conn.commit()
for u in (1, 2):
    db.save_connector("teams-agent", {"type": "push"}, user=u)
items = {
    "layoff": {"id": "c1", "kind": "chat", "title": "Chat with Sam Rivera",
               "body": "Sam Rivera: the layoff list is due Friday, keep it quiet", "occurred": 1796100000},
    "alert": {"id": "c2", "kind": "chat", "title": "Ops channel",
              "body": "Alert 'Disk space' was fired. We will terminate the instance and investigate.", "occurred": 1796100000},
    "plain": {"id": "c3", "kind": "chat", "title": "Lunch", "body": "Tacos at noon?", "occurred": 1796100000},
    "pr": {"id": "p1", "kind": "pull_request", "title": "Retry terminated workers",
           "body": "Fixes the complaint about terminated workers; investigate the slow query next.", "occurred": 1796100000},
    "artifact": {"id": "a1", "kind": "document", "title": "Team dashboard", "container": "Claude artifact",
                 "body": "Salary bands and bonus targets for the dashboard demo", "occurred": 1796100000},
}
for it in items.values():
    db.upsert("teams-agent", [clean_item(it)])
ids = {k: next(i["item_id"] for i in db.recent_items(None, 10) if i["title"] == v["title"]) for k, v in items.items()}
db.upsert("teams-agent", [clean_item({"id": "c9", "kind": "chat", "title": "Their chat",
                                      "body": "Salary review for the team", "occurred": 1796100000})], user=2)
theirs = db.recent_items(None, 10, user=2)[0]["item_id"]
pub = Publisher(db, None, hub_out)
pub.publish()

from notesearch import core, indexer as idx, server  # noqa: E402

ix = idx.Indexer(idx.config.load())
core.reader.check_every = 0  # the server sees each new snapshot at once
ok(ix.sync(), "the indexer publishes a snapshot")
ok(core.sensitive(user=1) == {"docs": {}, "cleared": []}, "with the check off (no enrichment yet), nothing is blurred")


# ------------------------------------------------------------------ 2. the model's check, through the index

class FakeModel:
    def __init__(self):
        self.prompts = []

    def generate(self, model, prompt, system="", **kw):
        self.prompts.append(prompt)
        if "Salary review for the team" in prompt:
            return "SENSITIVE pay: salary review"
        return "SENSITIVE layoffs: a planned layoff" if "layoff list" in prompt else "OK"  # the prompt itself names layoffs


enrich_n = [0]


def publish_enrichment(results: dict, enabled=("sensitivity",)):
    """An enrichment snapshot like the enricher's: the step's results ("sensitive"/"clear" + data)."""
    enrich_n[0] += 1
    snap = enrich / "snapshots" / f"e{enrich_n[0]:03d}"
    snap.mkdir(parents=True)
    c = sqlite3.connect(snap / "annotations.db")
    c.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);"
                    "CREATE TABLE annotations (enricher TEXT, key TEXT, text TEXT, data TEXT, PRIMARY KEY (enricher, key));"
                    "CREATE TABLE vectors (key TEXT PRIMARY KEY, model TEXT, vector BLOB);")
    c.execute("INSERT INTO meta VALUES ('enabled', ?)", (json.dumps(list(enabled)),))
    c.executemany("INSERT INTO annotations VALUES ('sensitivity', ?, ?, ?)",
                  [(k, r.text, json.dumps(r.data)) for k, r in results.items()])
    c.commit()
    c.close()
    (enrich / "CURRENT").write_text(snap.name)


def run_check(keys=None):
    """The enricher's step over the current notes snapshot (what the worker does), with a stand-in model."""
    model = FakeModel()
    step = Sensitivity(model)
    with core.snapshot().notes() as sdb:  # the server's reader (one per local folder)
        inputs = step.inputs(sdb, {}, Path("."))
    out = {i.key: step.process(i, {"model": "m"}) for i in inputs if keys is None or i.key in keys}
    return inputs, out, model


inputs, results, model = run_check()
ok({i.key for i in inputs} == {ids["layoff"], ids["alert"], theirs},
   "only documents with sensitive words are checked, and never pull requests, work items or Claude artifacts")
ok(all("Tacos" not in p for p in model.prompts) and any("layoff list" in p for p in model.prompts),
   "the model reads the passages around the words")

publish_enrichment({})  # turned on, nothing read yet: every document with the words waits, blurred
ix.sync()
s = core.sensitive(user=1)["docs"]
ok(set(s) == {ids["layoff"], ids["alert"]} and all(v["category"] == "unchecked" and v["by"] == "words" for v in s.values()),
   f"until the model has read them, documents with the words count as sensitive {s}")

publish_enrichment(results)
ix.sync()
s = core.sensitive(user=1)["docs"]
ok(set(s) == {ids["layoff"]} and s[ids["layoff"]]["category"] == "layoffs" and s[ids["layoff"]]["by"] == "model"
   and s[ids["layoff"]]["reason"] == "a planned layoff", f"the model's verdicts: the alert is cleared, the layoff stays {s}")
ok(set(core.sensitive(user=2)["docs"]) == {theirs}, "each person's own documents")

# the alert chat changes: its old "clear" no longer fits the text, so it waits for a new check
db.upsert("teams-agent", [clean_item(dict(items["alert"], body=items["alert"]["body"] + "\nAlso: HR wants to talk about Sam's complaint."))])
pub.publish()
ix.sync()
s = core.sensitive(user=1)["docs"]
ok(s.get(ids["alert"], {}).get("category") == "unchecked", "a changed document is blurred again until it's read again")
_, again, _ = run_check({ids["alert"]})
publish_enrichment({**results, **again})
ix.sync()
ok(ids["alert"] not in core.sensitive(user=1)["docs"], "read again: the new verdict counts")

# ------------------------------------------------------------------ 3. your marks

client = TestClient(build_app(db, None, pub, ADMIN, "i" * 40))
as1 = {"Authorization": f"Bearer {ADMIN}", "X-User-Id": "1"}
as2 = {"Authorization": f"Bearer {ADMIN}", "X-User-Id": "2"}
ok(client.put("/sensitivity", headers=as1, json={"doc_id": ids["layoff"], "mark": "maybe"}).status_code == 400,
   "a mark is sensitive, clear or auto")
for doc, mark in ((ids["layoff"], "clear"), (ids["plain"], "sensitive")):
    ok(client.put("/sensitivity", headers=as1, json={"doc_id": doc, "mark": mark}).json() == {"ok": True}, f"marked {mark}")
ok(client.put("/sensitivity", headers=as2, json={"doc_id": ids["alert"], "mark": "sensitive"}).status_code == 200,
   "someone else can send a mark on your document's id")
pub.publish()
ix.sync()
s = core.sensitive(user=1)
ok(set(s["docs"]) == {ids["plain"]} and s["docs"][ids["plain"]] == {"category": "marked", "reason": "", "by": "you"}
   and s["cleared"] == [ids["layoff"]], f"your marks win over the model, both ways {s}")
ok(ids["alert"] not in s["docs"], "a mark on someone else's document doesn't count")
client.put("/sensitivity", headers=as1, json={"doc_id": ids["pr"], "mark": "sensitive"})
pub.publish()
ix.sync()
ok(core.sensitive(user=1)["docs"].get(ids["pr"], {}).get("by") == "you", "your mark counts on a pull request too")
client.put("/sensitivity", headers=as1, json={"doc_id": ids["pr"], "mark": "auto"})
pub.publish()
ix.sync()
client.put("/sensitivity", headers=as1, json={"doc_id": ids["layoff"], "mark": "auto"})
pub.publish()
ix.sync()
s = core.sensitive(user=1)
ok(s["docs"].get(ids["layoff"], {}).get("by") == "model" and s["cleared"] == [], "undo: the model decides again")

publish_enrichment(results, enabled=())  # the check turned off
ix.sync()
ok(set(core.sensitive(user=1)["docs"]) == {ids["plain"]}, "with the check off, only your marks count")

# ------------------------------------------------------------------ 4. the server

web = TestClient(server.Auth(server.build_http_app(), "m" * 40, web_open=True, admin_token=ADMIN))
ok(set(web.get("/api/v1/sensitive").json()["docs"]) == {ids["plain"]}, "the open web UI gets the owner's")
ok(web.get("/api/v1/sensitive", headers=as2).json() == core.sensitive(user=2), "a person gets only their own")

# ------------------------------------------------------------------ 5. credentials: by their shape, no model
# (made-up values only)

for text in ["Bearer Token: Zq8Lm2Xv9Tn4Rb7Kc1Wd5Hs\nClientID: Pa3Nf6Jq0Ye8Uk2Mt4",
             "curl -H 'Authorization: Bearer Ab12Cd34Ef56Gh78Ij90'", "api_key = \"k3y-Th1s-1s-n0t-R3al-0k\"",
             "password: Tr0ub4dor&3", "client_secret=Qw3rTy-Ui0pAs-Df9Gh", "token is 9f8e7d6c5b4a39281706aabb",
             "export GH=ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8", "-----BEGIN RSA PRIVATE KEY-----",
             "postgres://app:" + "S3cretPw@db.local:5432/main", "AWS key AKIA" + "ABCDEFGHIJ234567"]:
    ok(sensitivity.credentials("Notes", text), f"a credential: {text[:30]!r}")
for text in ["The bearer token expires after an hour; ask for a new one.", "token: YOUR_API_KEY_HERE",
             "password: <your password>", "Set client_id = ${{ secrets.CLIENT_ID }} in the workflow",
             "Reset your password: go to settings", "token count: 1234567890123456", "api_key = ****************",
             "the client id is stored in Key Vault", "Use the access token from the login response",
             "secret: xxxxxxxxxxxxxxxxxxxx", "The PAT is in the team password manager"]:
    ok(not sensitivity.credentials("Notes", text), f"not a credential: {text[:40]!r}")

db.upsert("teams-agent", [clean_item({"id": "k1", "kind": "chat", "title": "Partner files",
                                      "body": "Files are on the share. Bearer Token: Zq8Lm2Xv9Tn4Rb7Kc1Wd5Hs "
                                              "ClientID: Pa3Nf6Jq0Ye8Uk2Mt4", "occurred": 1796100000}),
                          clean_item({"id": "k2", "kind": "pull_request", "title": "Add the sync job",
                                      "body": "config: api_key = \"k3y-Th1s-1s-n0t-R3al-0k\"", "occurred": 1796100000})])
cred = {i["title"]: i["item_id"] for i in db.recent_items(None, 20) if i["title"] in ("Partner files", "Add the sync job")}
pub.publish()
ix.sync()
s = core.sensitive(user=1)["docs"]
ok(all(s.get(d, {}).get("category") == "credentials" and s[d]["by"] == "pattern" for d in cred.values()),
   f"credentials are blurred with the model's check off, in a pull request too {s}")
inputs, _, _ = run_check()
ok(not set(cred.values()) & {i.key for i in inputs}, "the model never reads credentials")
publish_enrichment(results)
ix.sync()
ok(core.sensitive(user=1)["docs"].get(cred["Partner files"], {}).get("category") == "credentials", "and with it on")
client.put("/sensitivity", headers=as1, json={"doc_id": cred["Partner files"], "mark": "clear"})
pub.publish()
ix.sync()
ok(cred["Partner files"] in core.sensitive(user=1)["cleared"], "your mark wins over the pattern too")
print("all good")
