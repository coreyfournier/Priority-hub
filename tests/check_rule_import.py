"""Importing a skill as a review rule: SKILL.md becomes the rule, references/*.md its reference; reviews in the rule's
scope get the reference in their prompt; importing again updates the same rule; bad uploads are refused."""
import base64
import io
import tempfile
import zipfile
from pathlib import Path

from starlette.testclient import TestClient

from notesearch.hub.app import build_app
from notesearch.hub.notes import NoteStore
from notesearch.hub.review import MAX_RULE_CHARS, ReviewError, Reviews, _review_prompt
from notesearch.hub.store import HubDB

SKILL = """---
name: house-style-review
description: Review changes against the house engineering standards (S1-S3).
---

# House style review

1. Map each touched area to its standards.
2. Report blocking issues first.
"""
STANDARDS = "# Standards\n\nS1: every consumer MUST dead-letter what it can't handle.\nS2: money movement MUST be idempotent.\n"
PATTERNS = "# Patterns\n\nOutbox: write the event with the data in one transaction.\n"


def zipped(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
    return buf.getvalue()


tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
rv = Reviews(db, None, db.settings, lambda: [], "", "", "", "")

pack = zipped({"house-style-review/SKILL.md": SKILL, "house-style-review/references/standards.md": STANDARDS,
               "house-style-review/references/patterns.md": PATTERNS, "house-style-review/run.sh": "rm -rf /"})
r = rv.import_skill("house-style-review.zip", pack, "project:Payments")
assert r["name"] == "house-style-review" and r["scope"] == "project:Payments" and r["enabled"] and not r["replaced"], r
assert "house engineering standards" in r["text"] and "Report blocking issues first" in r["text"], r["text"]
assert r["reference_files"] == ["house-style-review/references/patterns.md", "house-style-review/references/standards.md"], r
assert "reference" not in r and r["source"].startswith("skill:house-style-review.zip "), r
full = next(x for x in rv.rules() if x["id"] == r["id"])
assert "S2: money movement MUST be idempotent" in full["reference"] and "rm -rf" not in full["reference"]

# only reviews in scope get it, and their prompt carries the reference with the instruction to answer in JSON
repo = {"key": "github:acme/pay", "project": "Payments", "label": "pay", "full_name": "acme/pay", "version": "",
        "status": "", "description": ""}
assert [x["name"] for x in rv.rules_for(repo)] == ["house-style-review"]
assert rv.rules_for(dict(repo, project="Other")) == []
pr = {"title": "t", "author": "a", "source_branch": "f", "target_branch": "main", "description": "", "work_items": [],
      "discussion": []}
prompt = _review_prompt(pr, repo, rv.rules_for(repo), [], "", "diff")
assert "--- Reference for rule 1 (house-style-review) ---" in prompt and "S1: every consumer" in prompt
assert "answer only in the JSON format" in prompt
assert "Rule references" not in _review_prompt(pr, repo, [{"name": "plain", "text": "x"}], [], "", "diff")

# a second import updates the same rule; turned off and scope kept when none is given
rv.save_rule(r["id"], {"name": r["name"], "text": r["text"], "scope": r["scope"], "enabled": False})
again = rv.import_skill("house-style-review.zip", zipped({"SKILL.md": SKILL, "references/standards.md": STANDARDS + "S3: new.\n"}), "")
assert again["id"] == r["id"] and again["replaced"] and not again["enabled"] and again["scope"] == "project:Payments", again
assert "S3: new." in next(x for x in rv.rules() if x["id"] == r["id"])["reference"]
assert len(rv.rules()) == 1
# editing the rule's text keeps its reference
rv.save_rule(r["id"], {"name": r["name"], "text": "edited", "scope": "all", "enabled": True})
assert "S3: new." in next(x for x in rv.rules() if x["id"] == r["id"])["reference"]

# long instructions: the rule points at them and they lead the reference
long_skill = SKILL.replace("2. Report blocking issues first.", "2. Report blocking issues first.\n" + "More detail. " * 900)
big = rv.import_skill("big.zip", zipped({"SKILL.md": long_skill.replace("house-style-review", "big-one")}), "all")
row = next(x for x in rv.rules() if x["id"] == big["id"])
assert len(row["text"]) < MAX_RULE_CHARS and "Apply the instructions in this rule's reference" in row["text"]
assert row["reference"].startswith("===== SKILL.md =====") and "More detail." in row["reference"]

# a single .md, and bad uploads
md = rv.import_skill("checklist.md", b"# Checklist\n\nEvery endpoint checks authorization.", "all")
assert md["name"] == "checklist" and md["reference_chars"] == 0
for name, data, msg in (("x.exe", b"MZ", ".zip or a .md"), ("x.zip", b"not a zip", "not a zip"),
                        ("x.zip", zipped({"a.md": "x", "b.md": "y"}), "no SKILL.md"),
                        ("x.zip", b"0" * 2_000_001, "too large")):
    try:
        rv.import_skill(name, data, "all")
        raise AssertionError(f"accepted {name}")
    except ReviewError as e:
        assert msg in str(e), (name, e)

# through the API
from zoneinfo import ZoneInfo
from notesearch.hub.app import Publisher
pub = Publisher(db, None, tmp / "pub")
pub.notes = NoteStore(tmp / "notes", ZoneInfo("UTC"), on_change=pub.notes_changed)
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40, reviews=rv))
A = {"Authorization": "Bearer " + "a" * 40}
res = c.post("/review-rules/import", headers=A, json={"filename": "api.zip", "data": base64.b64encode(
    zipped({"SKILL.md": SKILL.replace("house-style-review", "api-skill"), "references/s.md": STANDARDS})).decode(), "scope": "all"})
assert res.status_code == 201 and res.json()["name"] == "api-skill", res.text
assert c.post("/review-rules/import", headers=A, json={"filename": "x.zip", "data": "%%%"}).status_code == 400
listed = c.get("/review-rules", headers=A).json()["rules"]
assert all("reference" not in x for x in listed) and any(x["reference_chars"] for x in listed)
print("rule import ok")
