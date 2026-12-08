"""Your own pull requests: what each needs from you (changes requested, comments since your last reply, failing checks,
conflicts, ready to merge), from GitHub and Azure DevOps, and the ones that need you in Focus."""
from notesearch.hub.priority import Priorities
from notesearch.hub.review import AzureDevOps, GitHub, pr_status


class R:
    def __init__(self, data):
        self.data, self.status_code, self.text = data, 200, ""

    def json(self):
        return self.data


ME = {"login": "me", "id": 9}
GH = {
    "/user": ME,
    "/search/issues": {"items": [
        {"html_url": "https://github.com/o/r/pull/1", "repository_url": "https://api.github.com/repos/o/r", "number": 1},
        {"html_url": "https://github.com/o/r/pull/2", "repository_url": "https://api.github.com/repos/o/r", "number": 2},
        {"html_url": "https://github.com/o/r/pull/3", "repository_url": "https://api.github.com/repos/o/r", "number": 3}]},
    # 1: Riley asked for changes and commented after your last reply; a check fails
    "/repos/o/r/pulls/1": {"title": "One", "created_at": "2026-12-01T00:00:00Z", "draft": False, "head": {"sha": "a1"},
                           "requested_reviewers": [], "mergeable_state": "blocked"},
    "/repos/o/r/pulls/1/reviews": [{"user": {"login": "riley"}, "state": "CHANGES_REQUESTED", "submitted_at": "2026-12-03T10:00:00Z",
                                    "body": "Please regenerate the docs.", "html_url": "rv1"}],
    "/repos/o/r/issues/1/comments": [{"user": {"login": "me"}, "created_at": "2026-12-02T10:00:00Z", "body": "ready"},
                                     {"user": {"login": "github-actions[bot]", "type": "Bot"}, "created_at": "2026-12-04T10:00:00Z", "body": "plan"},
                                     {"user": {"login": "riley"}, "created_at": "2026-12-04T11:00:00Z", "body": "Also the grants.", "html_url": "c1"}],
    "/repos/o/r/pulls/1/comments": [],
    "/repos/o/r/commits/a1/check-runs": {"check_runs": [{"name": "docs", "status": "completed", "conclusion": "failure"},
                                                        {"name": "test", "status": "completed", "conclusion": "success"}]},
    # 2: approved, checks green: ready to merge
    "/repos/o/r/pulls/2": {"title": "Two", "created_at": "2026-12-01T00:00:00Z", "draft": False, "head": {"sha": "b2"},
                           "requested_reviewers": [], "mergeable_state": "clean"},
    "/repos/o/r/pulls/2/reviews": [{"user": {"login": "sam"}, "state": "APPROVED", "submitted_at": "2026-12-05T10:00:00Z", "body": ""}],
    "/repos/o/r/issues/2/comments": [], "/repos/o/r/pulls/2/comments": [],
    "/repos/o/r/commits/b2/check-runs": {"check_runs": [{"name": "test", "status": "completed", "conclusion": "success"}]},
    # 3: Dana asked for changes, you pushed a fix and asked Dana again: waiting on Dana, nothing for you
    "/repos/o/r/pulls/3": {"title": "Three", "created_at": "2026-12-01T00:00:00Z", "draft": False, "head": {"sha": "c3"},
                           "requested_reviewers": [{"login": "dana"}], "mergeable_state": "blocked"},
    "/repos/o/r/pulls/3/reviews": [{"user": {"login": "dana"}, "state": "CHANGES_REQUESTED", "submitted_at": "2026-12-03T10:00:00Z", "body": ""}],
    "/repos/o/r/issues/3/comments": [{"user": {"login": "me"}, "created_at": "2026-12-05T10:00:00Z", "body": "fixed, please look again"}],
    "/repos/o/r/pulls/3/comments": [],
    "/repos/o/r/commits/c3/check-runs": {"check_runs": []},
}


class GHClient:
    def get(self, url, headers=None, params=None):
        path = url.replace("https://api.github.com", "")
        assert path in GH, path
        return R(GH[path])


prs = {p["number"]: p for p in GitHub({}, {"token": "t"}).my_prs(GHClient(), [])}
one = [n["text"] for n in prs[1]["needs"]]
assert one == ["riley requested changes", "2 new comments from riley since your last reply", "checks failing: docs"], one
assert [c["body"] for c in prs[1]["new"]] == ["Please regenerate the docs.", "Also the grants."], prs[1]["new"]
assert [n["text"] for n in prs[2]["needs"]] == ["approved by sam: ready to merge"], prs[2]["needs"]
assert prs[3]["needs"] == [] and prs[3]["waiting_on"] == ["dana"], prs[3]

# a new comment changes the marker (a new Focus item after you marked the last one done); nothing new keeps it
is_me = lambda w: w == "me"
a = pr_status({"created": ""}, [], [{"who": "sam", "at": "2026-12-01", "body": "?"}], is_me, None, False)
b = pr_status({"created": ""}, [], [{"who": "sam", "at": "2026-12-01", "body": "?"}, {"who": "sam", "at": "2026-12-02", "body": "??"}], is_me, None, False)
c = pr_status({"created": ""}, [], [{"who": "sam", "at": "2026-12-01", "body": "?"}, {"who": "me", "at": "2026-12-03", "body": "done"}], is_me, None, False)
assert a["marker"] != b["marker"] and c["needs"] == [] and a["needs"][0]["text"] == "1 comment from sam", (a, c)

# Azure DevOps: a "waiting for author" vote and a conflict
ADO = {"connectionData": {"authenticatedUser": {"id": "u9", "providerDisplayName": "Me Person"}},
       "pullrequests": {"value": [{"pullRequestId": 7, "title": "Seven", "creationDate": "2026-12-01T00:00:00Z", "isDraft": False,
                                   "mergeStatus": "conflicts", "repository": {"name": "repo", "project": {"name": "Proj"}},
                                   "reviewers": [{"displayName": "Priya", "vote": -5}, {"displayName": "[Proj]\\Team", "vote": 0, "isContainer": True}]}]},
       "threads": {"value": [{"id": 1, "comments": [
           {"commentType": "text", "author": {"id": "u9", "displayName": "Me Person"}, "publishedDate": "2026-12-02T00:00:00Z", "content": "up"},
           {"commentType": "text", "author": {"id": "k1", "displayName": "Priya"}, "publishedDate": "2026-12-03T00:00:00Z", "content": "rename this"},
           {"commentType": "system", "author": {"id": "s"}, "publishedDate": "2026-12-04T00:00:00Z", "content": "policy"}]}]}}


class ADOClient:
    def get(self, url, headers=None, params=None):
        for k, v in ADO.items():
            if url.split("?")[0].endswith(k):
                return R(v)
        raise AssertionError(url)


ado = AzureDevOps({"org_url": "https://dev.azure.com/org"}, {"pat": "p"}).my_prs(ADOClient())
assert [n["text"] for n in ado[0]["needs"]] == ["Priya requested changes", "1 new comment from Priya since your last reply",
                                               "merge conflicts"], ado[0]["needs"]
assert ado[0]["url"].endswith("/Proj/_git/repo/pullrequest/7")

# Focus: only PRs that need you, scored with their reasons, grouped with PR reviews
class FakeReviews:
    def my_prs(self, max_age=0):
        return {"prs": list(prs.values()) + ado, "problems": []}


p = Priorities.__new__(Priorities)
p.reviews = FakeReviews()
items = p._my_prs()
assert sorted(i["extra"]["number"] for i in items) == [1, 2, 7], items
first = next(i for i in items if i["extra"]["number"] == 1)
assert first["kind"] == "my_pr" and first["waiting"] and first["url"] == "https://github.com/o/r/pull/1"
assert first["key"].startswith("mypr:") and "riley" in first["people"]
print("my PRs ok")
