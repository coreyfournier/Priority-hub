"""Documents written by Ask: cleaning, versions, downloads, search, the Ask tools, and one person's documents only."""
import json
import sqlite3
import tempfile
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from starlette.testclient import TestClient

from notesearch.hub.app import Publisher, build_app
from notesearch.hub.ask import Ask
from notesearch.hub.documents import Documents, clean_markdown, tables, to_csv, to_text
from notesearch.hub.notes import NoteStore
from notesearch.hub.store import HubDB
from zoneinfo import ZoneInfo

n_ok = 0


def ok(cond, what, detail=""):
    global n_ok
    assert cond, f"{what}: {detail}"
    n_ok += 1
    print("ok", what)


# ------------------------------------------------------------ cleaning
dirty = """# Plan
<script>alert(1)</script> one <b>two</b> <https://example.com/x> a<b <img src=x onerror=alert(1)
<SCRIPT
![pic](https://img.example/p?d=secret) ![local](files/a.png) ![up](../files/b.png) ![rel](other/c.png)
[ok](https://example.com/a_(b)) [bad](javascript:alert(1)) [data](data:text/html,xx) [mail](mailto:a@example.com)
[r]: javascript:alert(1)
<!-- hidden
comment -->
<iframe src="https://example.com"></iframe>
| Name | Value |
|---|---|
| a | =HYPERLINK("http://x") |
| b | +1 |
| c | plain, with comma |
```
<script>shown_as_code()</script>
```
```
unclosed <script>
"""
c = clean_markdown(dirty)
outside = c.split("```")[0]
ok("<script" not in outside.lower() and "<img" not in outside and "<b>" not in outside and "<iframe" not in outside,
   "no HTML tags outside code", outside)
ok("< img src=x" in outside and "a< b" in outside, "an unclosed tag can't start one", outside)
ok(c.count("![") == 1 and "![local](files/a.png)" in c,
   "the only image kept is the document's own file (files/<name>): others would load from elsewhere", c)
ok("[pic](https://img.example/p?d=secret)" in c and "../files" not in c and "other/c.png" not in c,
   "other images become links or text", c)
ok("javascript:" not in c and "data:" not in c, "no script or data addresses", c)
ok("[ok](https://example.com/a_(b))" in c and "[mail](mailto:a@example.com)" in c and "bad data" in c, "safe links kept", c)
ok("hidden" not in c and "comment" not in c, "comments removed")
ok("https://example.com/x" in c, "an autolink stays as its address")
ok("<script>shown_as_code()</script>" in c, "code blocks kept as written")
ok(c.rstrip().endswith("```") and c.count("```") == 4, "an unclosed code block is closed", c[-60:])
ok(clean_markdown("a\x00b‮c\r\nd") == "abc\nd", "control and direction characters removed")

# ------------------------------------------------------------ exports
t = tables(c)
ok(len(t) == 1 and t[0][0] == ["Name", "Value"] and len(t[0]) == 4, "tables found (header + rows)", t)
csv_text = to_csv(t[0])
ok(csv_text.startswith("﻿") and "'=HYPERLINK" in csv_text and "\r\nb,'+1\r\n" in csv_text, "CSV formulas neutralised", csv_text)
ok('"plain, with comma"' in csv_text, "CSV quoting")
txt = to_text("# Title\n\nSome **bold** and [a link](https://example.com).\n\n- [x] done\n- [ ] open\n\n| A | B |\n|---|---|\n| 1 | 2 |")
ok("Title\n=====" in txt and "Some bold and a link (https://example.com)." in txt and "[x] done" in txt and "A  B" in txt,
   "plain text", txt)

# ------------------------------------------------------------ store, versions, isolation
tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
clock = [1_800_000_000.0]
docs = Documents(db, user=1, now=lambda: clock[0])
other = Documents(db, user=2, now=lambda: clock[0])
heard = []
docs.on_change = lambda: heard.append(1)
d = docs.create("<b>Q1</b> plan", "## Goals\n\n- Ship\n\n<script>x()</script>", "A plan for Q1, asked for the offsite.", "ask1")
ok(d["title"] == "Q1 plan" and "<script>" not in d["body"] and d["version"] == 1 and heard, "created clean", d)
clock[0] += 60
d2 = docs.revise(d["id"], edits=[{"find": "- Ship", "replace": "- Ship the connector"}], note="goal detail")
ok(d2["version"] == 2 and "Ship the connector" in d2["body"], "revised by an edit")
try:
    docs.revise(d["id"], edits=[{"find": "nothing like this", "replace": "x"}])
    ok(False, "a missing find is refused")
except ValueError as e:
    ok("exactly once" in str(e), "a missing find is refused")
d3 = docs.revise(d["id"], append="| A | B |\n|---|---|\n| 1 | 2 |")
ok(d3["version"] == 3 and d3["tables"] == 1, "appended a table")
d4 = docs.restore(d["id"], 1)
ok(d4["version"] == 4 and "Ship the connector" not in d4["body"] and d4["versions"][0]["note"] == "restored version 1",
   "restore makes a new version", d4["versions"][:2])
ok(docs.get(d["id"], 2)["body"].count("Ship the connector") == 1, "an old version can be read")
ok(docs.list("offsite")["total"] == 1 and docs.list("nothing")["total"] == 0, "list searches the summary")
try:
    other.get(d["id"])
    ok(False, "another person can't read it")
except ValueError:
    ok(True, "another person can't read it")
ok(other.list()["total"] == 0, "another person's list is empty")
data, name, mime = docs.export(d["id"], "md")
ok(name == "Q1-plan.md" and data.decode().startswith("# Q1 plan") and mime.startswith("text/markdown"), "markdown download", name)
try:
    docs.export(d["id"], "html")
    ok(False, "html is not a download format")
except ValueError:
    ok(True, "html is not a download format")

# ------------------------------------------------------------ Ask writes and revises, through the hub
script, prompts = [], []


class Fake(BaseHTTPRequestHandler):
    def _j(self, o):
        b = json.dumps(o).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        self._j({"results": []})

    def do_POST(self):
        prompts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self._j({"text": json.dumps(script.pop(0))})

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=srv.serve_forever, daemon=True).start()
F = f"http://127.0.0.1:{srv.server_port}"
pub = Publisher(db, None, tmp / "pub")
pub.notes = NoteStore(tmp / "notes", ZoneInfo("Europe/London"), on_change=pub.notes_changed)
ask = Ask(db, db.settings, F, "", F, "a" * 40, None, today=lambda: date(2026, 12, 5))
ask.documents = docs
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40, ask=ask))
A = {"Authorization": "Bearer " + "a" * 40}


def wait(i):
    for _ in range(200):
        th = c.get(f"/ask/{i}", headers=A).json()["thread"]
        if th[-1]["status"] != "running":
            return th
        time.sleep(0.05)
    raise AssertionError("still running")


clock[0] += 60  # written later than the plan above
script[:] = [{"thought": "write", "tool": "write_document",
              "args": {"title": "Vendor comparison", "content": "## Options\n\n| Vendor | Cost |\n|---|---|\n| North | =1+1 |\n\n<img src=x onerror=alert(1)>",
                       "summary": "Compares two vendors for the payments migration, asked for before Friday's call."}},
             {"answer": "I wrote **Vendor comparison** in your Documents."}]
a = c.post("/ask", headers=A, json={"question": "Write me a vendor comparison"}).json()
q = wait(a["id"])[-1]
ok(q["status"] == "done" and len(q["documents"]) == 1 and q["documents"][0]["action"] == "written", "Ask wrote a document", q)
doc_id = q["documents"][0]["id"]
ok("write_document" in prompts[0]["system"] and "Documents:" in prompts[0]["system"], "the tools and guide are offered")
script[:] = [{"tool": "revise_document", "args": {"id": doc_id, "append": "## Decision\n\nNorth.", "note": "added the decision"}},
             {"answer": "Added the decision."}]
f = c.post("/ask", headers=A, json={"question": "Add the decision: North", "parent_id": a["id"]}).json()
q2 = wait(f["id"])[-1]
ok(f"id {doc_id}: Vendor comparison" in prompts[-2]["prompt"], "a follow-up knows the conversation's documents",
   prompts[-2]["prompt"][-300:])
ok(q2["documents"][0]["action"] == "revised" and q2["documents"][0]["version"] == 2, "Ask revised it", q2["documents"])

r = c.get("/documents", headers=A).json()
ok(r["total"] == 2 and r["documents"][0]["id"] == doc_id, "listed newest first", r)
g = c.get(f"/documents/{doc_id}", headers=A).json()
ok("<img" not in g["body"] and "## Decision" in g["body"] and g["tables"] == 1 and g["ask_id"] == a["id"], "read through the hub")
resp = c.get(f"/documents/{doc_id}/download/csv", headers=A)
ok(resp.status_code == 200 and "attachment" in resp.headers["content-disposition"] and resp.headers["x-content-type-options"] == "nosniff"
   and "sandbox" in resp.headers["content-security-policy"] and "'=1+1" in resp.text, "CSV download is an inert attachment",
   dict(resp.headers))
ok(c.get(f"/documents/{doc_id}/download/txt", headers=A).headers["content-type"].startswith("text/plain"), "text download")
ok(c.get(f"/documents/{doc_id}/download/exe", headers=A).status_code == 400, "unknown format refused")
ok(c.get("/documents/000000000000", headers=A).status_code == 404, "unknown document 404")
ok(c.patch(f"/documents/{doc_id}", headers=A, json={"title": "Vendors <i>2027</i>"}).json()["title"] == "Vendors 2027", "rename cleaned")
ok(c.post(f"/documents/{doc_id}/restore", headers=A, json={"version": 1}).json()["version"] == 3, "restore through the hub")

# search: the summary, then the current version's full text
snap = pub.publish()
con = sqlite3.connect(tmp / "pub" / "snapshots" / snap / "sources.db")
rows = con.execute("SELECT doc_id, kind, title, body FROM docs WHERE source = 'documents'").fetchall()
mine = [r for r in rows if r[0] == f"doc:{doc_id}"]
current = docs.get(doc_id)["body"]
ok(len(mine) == 1 and mine[0][1] == "ai_document" and mine[0][3].startswith("Compares two vendors for the payments")
   and mine[0][3].endswith(current.strip()) and "| North |" in mine[0][3], "search gets the summary and the full text", rows)
docs.revise(doc_id, append="Zanzibar shortlist.", note="a word only in the body")
snap = pub.publish()
con = sqlite3.connect(tmp / "pub" / "snapshots" / snap / "sources.db")
body = con.execute("SELECT body FROM docs WHERE doc_id = ?", (f"doc:{doc_id}",)).fetchone()[0]
ok("Zanzibar shortlist" in body and body.count("| North |") == 1, "a new version replaces the old text in search")
sig = con.execute("SELECT signature FROM docs WHERE doc_id = ?", (f"doc:{doc_id}",)).fetchone()[0]
ok(sig.endswith("|full1"), "the signature says what the text is made of, so existing documents are read again", sig)
ok(c.delete(f"/documents/{doc_id}", headers=A).json()["ok"] and c.get(f"/documents/{doc_id}", headers=A).status_code == 404, "deleted")

print(f"{n_ok} checks: ALL DOCUMENT CHECKS PASSED")
