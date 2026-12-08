"""A PR whose discussion is mostly large bot output (CI plans) still shows every person's comment: in the review's
discussion, in Ask's pr_overview and pr_discussion, and review summaries reach the watcher."""
from notesearch.hub.ask import MAX_OBSERVATION, Ask
from notesearch.hub.review import GitHub, _discussion_text, bot_line, is_bot

PLAN = "### Terraform Plan: Azure prod environment\n| CHANGE | RESOURCE |\n" + "| update | x |\n" * 4000
BOT = {"login": "github-actions[bot]", "type": "Bot", "id": 1}
ASKS = "Couple things before I approve this one.\n1. The docs check is failing.\n2. Show it works.\n3. Move the grants."


class R:
    def __init__(self, data):
        self.data, self.status_code, self.text = data, 200, ""

    def json(self):
        return self.data


class Client:
    def __init__(self):
        self.calls = []

    def get(self, url, headers=None, params=None):
        self.calls.append(url)
        if url.endswith("/pulls/7"):
            return R({"title": "t", "body": "d", "user": {"login": "me"}, "html_url": "u", "head": {"ref": "f", "sha": "h"},
                      "base": {"ref": "main"}, "merged": False, "state": "open"})
        if url.endswith("/files"):
            return R([])
        if url.endswith("/issues/7/comments"):
            return R([
                {"id": 1, "user": BOT, "body": PLAN, "created_at": "2026-12-03T15:15:35Z"},
                {"id": 2, "user": {"login": "riley", "type": "User", "id": 2}, "body": ASKS, "created_at": "2026-12-03T18:33:30Z"},
                {"id": 3, "user": BOT, "body": PLAN, "created_at": "2026-12-04T13:02:15Z"},
                {"id": 4, "user": {"login": "infracost[bot]", "id": 3}, "body": "[//]: <> (x)\n<h3>Infracost report</h3>" + "y" * 5000,
                 "created_at": "2026-12-04T13:02:16Z"},
                {"id": 5, "user": {"login": "me", "type": "User", "id": 9}, "body": "Point 2: still doesn't work" * 300,
                 "created_at": "2026-12-07T13:02:29Z"},
            ])
        if url.endswith("/pulls/7/comments"):
            return R([])
        if url.endswith("/pulls/7/reviews"):
            return R([{"id": 50, "state": "CHANGES_REQUESTED", "user": {"login": "sam", "id": 5}, "body": "Please add a test.",
                       "submitted_at": "2026-12-05T10:00:00Z", "html_url": "rv"},
                      {"id": 51, "state": "APPROVED", "user": {"login": "riley", "id": 2}, "body": "",
                       "submitted_at": "2026-12-06T10:00:00Z"}])
        raise AssertionError(url)


assert is_bot(BOT) and is_bot({"login": "infracost[bot]"}) and not is_bot({"login": "riley", "type": "User"})
assert bot_line(PLAN).startswith("(bot output: Terraform Plan: Azure prod environment;"), bot_line(PLAN)
assert "Infracost report" in bot_line("[//]: <> (x)\n<h3>Infracost report</h3>")

gh = GitHub({}, {"token": "t"})
ref = {"owner": "o", "repo": "r", "number": 7}
pr = gh.fetch(Client(), ref)
text = "\n".join(pr["discussion"])
assert "Move the grants" in text and "Please add a test" in text and "riley approved" in text, text[:2000]
assert len(text) < 8000, len(text)  # the plans are one line each, the long reply is cut
assert "(cut)" in text
assert not any(c["author"].endswith("[bot]") for c in pr["comments"]), pr["comments"]  # bots aren't review threads

# what the review prompt and Ask's overview see: the reviewer's asks survive even in the short form
for limit in (2500, 12_000, MAX_OBSERVATION - 200):
    d = _discussion_text(pr["discussion"], limit)
    assert "Move the grants" in d, (limit, d)


class Snap:
    pass


ask = Ask.__new__(Ask)
ask.reviews = type("Rv", (), {"pr_file_url": staticmethod(lambda *a, **k: "")})()
snap = {"review": {"pr_url": "u", "result": {"summary": "s", "findings": []}}, "pr": pr, "ref": ref, "texts": {}}
obs, _ = ask._review_tool(snap, "pr_overview", {}, {})
assert "Move the grants" in obs[:MAX_OBSERVATION], obs[:MAX_OBSERVATION]
obs, summary = ask._review_tool(snap, "pr_discussion", {}, {})
assert "Move the grants" in obs and len(obs) <= MAX_OBSERVATION and "comment(s)" in summary, summary

# the watcher: review summaries are comments; bot output isn't news
state = gh.poll(Client(), ref, None)
kinds = {c["id"]: c["kind"] for c in state["comments"]}
assert kinds.get("rv:50") == "review_body", kinds
assert "rv:51" not in kinds  # an approval with no text
assert "ic:1" not in kinds and "ic:4" not in kinds and kinds.get("ic:2") == "issue_comment", kinds
print("review discussion ok")
