import json, sys, tempfile, threading, time
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from starlette.testclient import TestClient
from notesearch.hub.app import Publisher, build_app
from notesearch.hub.ask import Ask
from notesearch.hub.notes import NoteStore
from notesearch.hub.store import HubDB
from zoneinfo import ZoneInfo

script, prompts = [], []
class Fake(BaseHTTPRequestHandler):
    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"]))); prompts.append(b)
        reply = script.pop(0)
        d = json.dumps({"text": json.dumps(reply)}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(d))); self.end_headers(); self.wfile.write(d)
    def log_message(self, *a): pass
srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake); threading.Thread(target=srv.serve_forever, daemon=True).start()
F = f"http://127.0.0.1:{srv.server_port}"

SCORE = "\n".join(["def main(df_in):", "    df_fe = df_in.drop(columns=IDS)", "    _report_categorical_unseen(df_fe)", "    X = apply_fe_pipeline(df_fe)"])
class FakeReviews:
    def get(self, rid):
        assert rid == "abcdefabcdef"
        return {"id": rid, "status": "done", "pr_url": "https://github.com/o/r/pull/5",
                "result": {"risk": "medium", "summary": "Adds a report.", "findings": [
                    {"id": "f1", "severity": "major", "file": "score.py", "line": 3, "title": "df_fe is post-FE",
                     "comment": "Called on encoded output", "rationale": "guess", "verification": {"verdict": "unsure"}}],
                    "dropped": [{"id": "f2", "severity": "minor", "file": "score.py", "line": 1, "title": "dropped one",
                                 "comment": "x", "verification": {"verdict": "refuted", "reason": "line 2 shows"}}]}}
    def snapshot(self, rid):
        return {"review": self.get(rid), "ref": {"host": "github", "owner": "o", "repo": "r"}, "texts": {},
                "pr": {"title": "Report unseen categories", "author": "rad", "source_branch": "f", "target_branch": "main",
                       "head_commit": "h1", "description": "desc", "discussion": ["[2026-12-04] sam: looks fine"],
                       "files": [{"path": "score.py", "status": "modified", "patch": "@@ -1,3 +1,4 @@\n def main(df_in):\n+    df_fe = df_in.drop(columns=IDS)\n"}]}}
    def pr_file_text(self, snap, path):
        return SCORE if path == "score.py" else ""
    def pr_file_url(self, snap, path, start=None, end=None):
        return f"https://github.com/o/r/blob/h1/{path}" + (f"#L{start}-L{end}" if start else "")

tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
pub = Publisher(db, None, tmp / "pub"); pub.notes = NoteStore(tmp / "notes", ZoneInfo("America/Chicago"), on_change=pub.notes_changed)
ask = Ask(db, db.settings, F, "", F, "a" * 40, None, today=lambda: date(2026, 12, 5)); ask.reviews = FakeReviews()
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40, ask=ask)); A = {"Authorization": "Bearer " + "a" * 40}

def wait(i):
    for _ in range(100):
        t = c.get(f"/ask/{i}", headers=A).json()["thread"]
        if t[-1]["status"] != "running":
            return t
        time.sleep(0.05)
    raise AssertionError("still running")

script[:] = [{"tool": "finding", "args": {"n": "F1"}}, {"tool": "pr_search", "args": {"query": "df_fe"}},
             {"tool": "pr_file", "args": {"path": "score.py", "start_line": 1, "end_line": 4}}, {"tool": "pr_diff", "args": {"path": "score.py"}},
             {"tool": "pr_overview", "args": {}},
             {"answer": "F1 is wrong: df_fe is built before feature engineering [S2], which runs later [S2]."}]
a = c.post("/ask", headers=A, json={"question": "Is F1 right?", "review_id": "abcdefabcdef"}).json()
t = wait(a["id"]); q = t[-1]
assert q["status"] == "done", q
sysmsg = prompts[0]["system"]
assert "pr_file" in sysmsg and "F1 [major] score.py:3 df_fe is post-FE (check: unsure)" in sysmsg and "F2 [minor]" in sysmsg and "(dropped by the check)" in sysmsg, sysmsg[-900:]
assert [s["tool"] for s in q["steps"]] == ["finding", "pr_search", "pr_file", "pr_diff", "pr_overview"], q["steps"]
assert not any(s["summary"].startswith("error") for s in q["steps"]), q["steps"]
src = q["sources"]["S2"]
assert src["type"] == "pr_file" and src["url"] == "https://github.com/o/r/blob/h1/score.py#L1-L4", src
assert '"rationale": "guess"' in prompts[1]["prompt"] and "     2  df_fe = df_in.drop" in prompts[2]["prompt"].replace("    df_fe", "df_fe") or "df_fe" in prompts[2]["prompt"]
assert "     2      df_fe = df_in.drop(columns=IDS)" in prompts[3]["prompt"], prompts[3]["prompt"][-600:]
print("review tools ok:", q["answer"])

# a follow-up stays on the review; history by review
script[:] = [{"answer": "Ask why the report runs before FE [S2]."}]
f = c.post("/ask", headers=A, json={"question": "What should I ask the author?", "parent_id": a["id"]}).json()
t = wait(f["id"])
assert t[-1]["review_id"] == "abcdefabcdef" and "pr_overview" in prompts[-1]["system"]
h = c.get("/ask", headers=A, params={"review_id": "abcdefabcdef"}).json()["asks"]
assert [x["id"] for x in h] == [f["id"]], h
# ordinary questions don't get the review tools
script[:] = [{"answer": "No."}]
g = c.post("/ask", headers=A, json={"question": "plain"}).json(); wait(g["id"])
assert "pr_file" not in prompts[-1]["system"]
assert c.get("/ask", headers=A, params={"review_id": "abcdefabcdef"}).json()["asks"][0]["id"] == f["id"]
print("ALL REVIEW-ASK TESTS PASSED")
