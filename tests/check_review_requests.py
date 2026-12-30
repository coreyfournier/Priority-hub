import json, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from notesearch.hub import review as rv
from notesearch.hub.store import HubDB

ME = "me-id"
def gh(n, author="dev", state="open", draft=False, typ="User"):
    return {"number": n, "title": f"PR {n}", "html_url": f"https://github.com/o/r/pull/{n}", "repository_url": "https://api/repos/o/r",
            "user": {"login": author, "type": typ}, "created_at": f"2026-12-0{n % 9 + 1}T00:00:00Z", "state": state, "draft": draft}
def ado(n, vote=0, declined=False, status="active", creator="x", mine=True, required=True, draft=False):
    reviewers = [{"id": "group-id", "vote": 0, "isContainer": True}]
    if mine:
        reviewers.append({"id": ME, "vote": vote, "hasDeclined": declined, "isRequired": required})
    return {"pullRequestId": n, "title": f"ADO {n}", "status": status, "isDraft": draft, "createdBy": {"id": creator, "displayName": "Morgan"},
            "creationDate": "2026-12-03T00:00:00Z", "reviewers": reviewers, "repository": {"name": "Model.Pipeline", "project": {"name": "Contoso"}}}

class Fake(BaseHTTPRequestHandler):
    def _j(self, o):
        d = json.dumps(o).encode(); self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(d))); self.end_headers(); self.wfile.write(d)
    def do_GET(self):
        u = urlsplit(self.path); q = parse_qs(u.query)
        if u.path == "/gh/search/issues":
            qq = q["q"][0]
            assert "is:open" in qq and "org:o" in qq, qq
            assert "user-review-requested:@me" in qq, "team requests are not listed"
            return self._j({"items": [gh(1), gh(2, draft=True), gh(5, state="closed")]})
        if u.path == "/gh/user":
            return self._j({"login": "jordan", "id": 1})
        if u.path == "/gh/repos/o/r/pulls/7":   # tagged in a chat, open, not reviewed
            return self._j({"state": "open", "merged": False, "user": {"login": "sam"}, "title": "Tagged PR", "html_url": "https://github.com/o/r/pull/7", "created_at": "2026-12-04T00:00:00Z"})
        if u.path == "/gh/repos/o/r/pulls/7/reviews":
            return self._j([])
        if u.path == "/gh/repos/o/r/pulls/8":   # tagged, but already reviewed
            return self._j({"state": "open", "merged": False, "user": {"login": "sam"}, "title": "Reviewed", "html_url": "https://github.com/o/r/pull/8"})
        if u.path == "/gh/repos/o/r/pulls/8/reviews":
            return self._j([{"user": {"login": "jordan"}, "state": "APPROVED"}])
        if u.path == "/gh/repos/o/r/pulls/9":   # tagged, but merged
            return self._j({"state": "closed", "merged": True, "user": {"login": "sam"}})
        if u.path == "/ado/Contoso/_apis/connectionData":
            return self._j({"authenticatedUser": {"id": ME, "providerDisplayName": "Jordan"}})
        if u.path == "/ado/Contoso/_apis/git/pullrequests":
            assert q["searchCriteria.reviewerId"] == [ME] and q["searchCriteria.status"] == ["active"], q
            return self._j({"value": [ado(10), ado(11, vote=10), ado(12, vote=-5), ado(13, declined=True), ado(14, status="completed"),
                                      ado(15, creator=ME), ado(16, mine=False), ado(17, required=False, draft=True)]})
        self._j({"message": "unexpected " + u.path})
    def log_message(self, *a): pass

srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake); threading.Thread(target=srv.serve_forever, daemon=True).start()
F = f"http://127.0.0.1:{srv.server_port}"
db = HubDB(Path(tempfile.mkdtemp()) / "hub.db")
conns = [{"name": "gh", "type": "github", "settings": {"api_url": F + "/gh", "orgs": ["o"]}, "secrets": {"token": "t"}},
         {"name": "ado", "type": "azure_devops", "settings": {"org_url": F + "/ado/Contoso"}, "secrets": {"pat": "p"}},
         {"name": "mail", "type": "outlook_com", "settings": {}, "secrets": {}}]
db.update_settings({"my_names": ["Jordan Lee", "Jordan"]})
db.save_connector("teams", {"type": "push"})
from notesearch.hub.store import clean_item
chat = chr(10).join([
    "09:00 Sam Lee: Jordan could you review https://github.com/o/r/pull/7 please",   # tagged
    "09:05 Sam Lee: https://github.com/o/r/pull/8",                                 # link first ...
    "09:06 Sam Lee: Jordan can you look at the one above",                           # ... then the tag
    "09:10 Ann: everyone please review https://github.com/o/r/pull/10",             # no tag: not listed
    "09:20 Jordan Lee: here is mine https://github.com/o/r/pull/11 Jordan",      # my own message
    "09:30 Sam Lee: Jordan this one merged https://github.com/o/r/pull/9",
    "09:40 Sam Lee: Jordan and this one too https://github.com/o/r/pull/1"])          # also a direct request
db.upsert("teams", [clean_item({"id": "c1|2026-12-05", "kind": "chat", "title": "Payments chat (2026-12-05)", "body": chat,
                                "occurred": time.time() - 3600})])
reviews = rv.Reviews(db, None, db.settings, lambda: conns, "", "", "", "")
db.conn.execute("INSERT INTO reviews (id, user_id, pr_url, status, created) VALUES ('aaaaaaaaaaaa', 1, 'https://github.com/o/r/pull/7', 'done', 1)"); db.conn.commit()
out = reviews.review_requests()
assert out["problems"] == [], out["problems"]
got = {(x["host"], x["number"]): x for x in out["prs"]}
assert set(got) == {("github", 1), ("github", 2), ("github", 7), ("ado", 10), ("ado", 17)}, sorted(got)
assert got[("github", 1)]["reason"] == "reviewer" and got[("github", 1)]["tagged"]["by"] == "Sam Lee", "reviewer and also tagged"
assert got[("github", 7)]["reason"] == "tagged" and got[("github", 7)]["tagged"]["chat"].startswith("Payments chat"), got[("github", 7)]
assert got[("github", 2)]["draft"]
assert got[("github", 7)]["review_id"] == "aaaaaaaaaaaa", "reviews already made here are linked"
assert got[("ado", 10)]["required"] and not got[("ado", 17)]["required"] and got[("ado", 17)]["draft"]
assert got[("ado", 10)]["url"].endswith("/Contoso/_git/Model.Pipeline/pullrequest/10")
again = reviews.review_requests()
assert again["at"] == out["at"] and not again["refreshing"], "kept: no new fetch within a minute"
assert out["marked"] == []
# kept in the database: after a restart the list is shown at once, without asking GitHub or Azure DevOps
fresh = rv.Reviews(db, None, db.settings, lambda: [], "", "", "", "")
assert fresh.review_requests()["at"] == out["at"], "the kept list, from the database"
# older than a minute: the kept list at once, a fresh one fetched in the background; the page hears if it changed
heard = []
reviews.on_change = heard.append
reviews._lists["requests"]["at"] -= 120
old = reviews._lists["requests"]["at"]
stale = reviews.review_requests()
assert stale["at"] == old and stale["refreshing"], (stale["at"], old, stale.get("refreshing"))
for _ in range(100):
    if not reviews._lists_running:
        break
    time.sleep(0.05)
assert reviews.review_requests()["at"] > old, "the background fetch replaced it"
assert heard == [], "nothing changed: the pages aren't told"
reviews.on_change = lambda topic: None

# "Reviewed": you reviewed it elsewhere. It moves off the list into "marked", and into your past reviews
m = reviews.mark_reviewed("https://github.com/o/r/pull/1", "PR 1", "dev", "o/r")
assert m["status"] == "reviewed" and m["pr"]["author"] == "dev" and m["repo_key"], m
assert reviews.mark_reviewed("https://github.com/o/r/pull/1/")["id"] == m["id"], "marking twice keeps one record"
out = reviews.review_requests()
assert ("github", 1) not in {(x["host"], x["number"]) for x in out["prs"]}, "marked PRs leave the list"
assert [(x["number"], x["marked_id"]) for x in out["marked"]] == [(1, m["id"])], out["marked"]
assert m["id"] in {r["id"] for r in db.repo("reviews").recent(1, 50)}, "kept with past reviews"
assert m["id"] not in reviews.data.ids(1), "not an AI review: left out of exports and watching"
reviews.delete(m["id"])  # undo
out = reviews.review_requests()
assert ("github", 1) in {(x["host"], x["number"]) for x in out["prs"]} and out["marked"] == [], "undo puts it back"
print("ALL REVIEW-REQUEST TESTS PASSED: closed, voted, declined, your own, group-only and marked-reviewed PRs are left out")
