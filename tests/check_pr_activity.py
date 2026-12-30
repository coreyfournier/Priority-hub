"""The GitHub and Azure DevOps collectors record each pull request's activity with times (for the time metrics):
opened, comments, votes, pushes, merged, and whether you did it. The APIs are stood in for by functions."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from notesearch.collect import azure_devops, github
from notesearch.collect.base import HTTPError


def ok(cond, what):
    if not cond:
        raise SystemExit(f"FAILED: {what}")
    print("ok:", what)


emitted = []
ctx = SimpleNamespace(emit=emitted.append, settings={"projects": ["Ledger"]})

# ------------------------------------------------------------------ GitHub

API = "https://api.github.test"


def gh_http(method, url, **kw):
    base = f"{API}/repos/org/ledger/pulls/7"
    if url == "https://api.github.test/repos/org/ledger/issues/7/comments":
        return [{"user": {"login": "sam"}, "created_at": "2026-11-30T09:00:00Z", "body": "please look"},
                {"user": {"login": "me"}, "created_at": "2026-11-30T14:00:00Z", "body": "looking"}]
    if url == f"{base}/reviews":
        return [{"user": {"login": "me"}, "state": "APPROVED", "submitted_at": "2026-11-30T14:10:00Z", "body": ""},
                {"user": {"login": "me"}, "state": "COMMENTED", "submitted_at": "2026-11-30T14:05:00Z", "body": ""}]
    if url == f"{base}/comments":
        return [{"user": {"login": "me"}, "created_at": "2026-11-30T14:04:00Z", "body": "nit"}]
    if url == f"{base}/commits":
        raise HTTPError(403, "no access to commits", url)  # one part unreadable: the rest still counts
    raise AssertionError(url)


github.http = gh_http
item = {"repository_url": f"{API}/repos/org/ledger", "number": 7, "user": {"login": "sam"}, "state": "closed",
        "title": "faster export", "html_url": "https://github.test/org/ledger/pull/7", "comments": 2,
        "comments_url": f"{API}/repos/org/ledger/issues/7/comments", "created_at": "2026-11-30T08:00:00Z",
        "updated_at": "2026-11-30T16:00:00Z", "pull_request": {"merged_at": "2026-11-30T16:00:00Z"}}
names = {"sam": "Sam Rivera", "me": "Jordan Lee"}
github._emit(ctx, API, {}, item, "pr", 20, lambda login: names.get(login, login), "me")
act = emitted[-1]["metadata"]["activity"]
got = [(e["at"][11:16], e["what"], e["who"], e["me"]) for e in act]
print(got)
ok(got == [("08:00", "opened", "Sam Rivera", False), ("09:00", "comment", "Sam Rivera", False),
           ("14:00", "comment", "Jordan Lee", True), ("14:04", "comment", "Jordan Lee", True),
           ("14:10", "vote", "Jordan Lee", True), ("16:00", "merged", "", False)],
   "GitHub: opened, PR and code comments, the approval (an empty COMMENTED review is not a comment), merged; in order")
github._emit(ctx, API, {}, {**item, "pull_request": None, "comments": 0}, "issue", 20, lambda x: x, "me")
ok("activity" not in emitted[-1]["metadata"], "issues carry no activity")

# ------------------------------------------------------------------ Azure DevOps

ORG = "https://dev.azure.test/org"
recent = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.1234567Z")
old = (datetime.now(timezone.utc) - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
prs = [{"pullRequestId": 41, "status": "active", "title": "retry transfers", "creationDate": old,
        "createdBy": {"id": "me-id", "displayName": "Jordan Lee"}, "repository": {"id": "r1", "name": "ledger"},
        "reviewers": [{"displayName": "Sam Rivera"}], "sourceRefName": "refs/heads/x", "targetRefName": "refs/heads/main"},
       {"pullRequestId": 40, "status": "completed", "title": "old one", "creationDate": old, "closedDate": old,
        "createdBy": {"id": "sam-id", "displayName": "Sam Rivera"}, "repository": {"id": "r1", "name": "ledger"}}]


def ado_http(method, url, **kw):
    if url.endswith("/_apis/git/pullrequests"):
        return {"value": prs}
    if url.endswith("/pullRequests/41/threads"):
        return {"value": [
            {"comments": [{"commentType": "text", "author": {"id": "sam-id", "displayName": "Sam Rivera"},
                           "publishedDate": recent},
                          {"commentType": "text", "author": {"id": "me-id", "displayName": "Jordan Lee"},
                           "publishedDate": recent, "isDeleted": True}]},
            {"properties": {"CodeReviewThreadType": {"$value": "VoteUpdate"}},
             "comments": [{"commentType": "system", "author": {"id": "sam-id", "displayName": "Sam Rivera"},
                           "publishedDate": recent}]},
            {"properties": {"CodeReviewThreadType": {"$value": "RefUpdate"}},
             "comments": [{"commentType": "system", "author": {"id": "me-id", "displayName": "Jordan Lee"},
                           "publishedDate": recent}]},
            {"properties": {"CodeReviewThreadType": {"$value": "ReviewersUpdate"}},
             "comments": [{"commentType": "system", "author": {"id": "me-id", "displayName": "Jordan Lee"},
                           "publishedDate": recent}]}]}
    raise AssertionError(url)


azure_devops.http = ado_http
emitted.clear()
azure_devops._pull_requests(ctx, ORG, {}, datetime.now(timezone.utc) - timedelta(days=7), "me-id")
ok([e["id"] for e in emitted] == ["41"], "an open PR is read even when its dates are old; an old closed one isn't")
act = emitted[0]["metadata"]["activity"]
ok([(e["what"], e["who"], e["me"]) for e in act] == [("opened", "Jordan Lee", True), ("comment", "Sam Rivera", False),
                                                      ("vote", "Sam Rivera", False), ("push", "Jordan Lee", True)],
   "Azure DevOps: opened, comments (not deleted ones), votes and pushes from system threads; other updates left out")
ok(emitted[0]["occurred"] == recent, "the PR is placed at its latest activity")
print("ALL PR ACTIVITY CHECKS PASSED")
