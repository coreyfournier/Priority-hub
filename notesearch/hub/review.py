"""PR reviews: fetch a pull request, gather context from notes, sources and code, apply the user's rules with a model,
and post the comments the user selects.

Before it starts, the reviewer sees a page for the PR (prepare): what it changes (its facts and a short summary from
the quick model), the rules and repository instructions that will apply, and a choice of model: the review model or,
when one is set, the coding model (each with its own endpoint).

Flow (one background job per review):
1. Fetch the PR (GitHub or Azure DevOps): title, description, changed files with diffs, existing discussion, and for
   Azure DevOps its linked work items.
2. Plan: a small model turns the PR into search queries (topics, people, decisions, identifiers).
3. Gather: search notes and ingested sources (meetings, transcripts, chats, email, pages) and other repositories'
   code through the server's REST API; add the repository catalog's descriptions and the user's rules.
4. Review: a stronger model returns findings as JSON. Each has a comment to post (self-contained, never quoting
   private notes) and a private rationale with cited sources, shown only to the user.
5. Post: only what the user selects, after editing, as inline comments where the line is in the diff.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
import threading
import time
import traceback
import urllib.parse
import uuid

import httpx

from .. import users
from ..users import OWNER

log = logging.getLogger("notesearch.hub")

MAX_FILES = 80
MAX_FILE_DIFF_CHARS = 15_000
MAX_DIFF_CHARS = 120_000
MAX_CONTEXT_CHARS = 45_000
MAX_CODE_CONTEXT_CHARS = 20_000
MAX_DISCUSSION_CHARS = 12_000   # the newest comments are kept when a PR's discussion is longer
MAX_RULE_CHARS = 8_000          # a rule's own text: what to check
MAX_REFERENCE_CHARS = 120_000   # documents a rule carries (from an imported skill): standards, reference designs
MAX_REFERENCES_IN_PROMPT = 150_000  # all the references one review includes
MAX_SKILL_BYTES = 2_000_000     # an uploaded skill (.zip or .md)
MAX_COMMENT_CHARS = 3_000       # one person's comment in the discussion: a long one can't push the others out
MAX_CONVENTIONS_CHARS = 16_000  # the repository's own instructions (CLAUDE.md, AGENTS.md, ...)
CONVENTION_FILES = ("CLAUDE.md", "AGENTS.md")  # also looked for in the folders of the changed files
ROOT_CONVENTION_FILES = ("CLAUDE.md", "AGENTS.md", ".github/copilot-instructions.md", "CONTRIBUTING.md")
SEVERITIES = ("blocker", "major", "minor", "nit", "question")
PREPARED_SECONDS = 600          # a prepared PR (and its summary) is reused this long, so starting needn't fetch it twice
SUMMARY_SYSTEM = """You brief a senior engineer who is about to review a pull request. From its title, description,
changed files and diff, say what it changes and why, in plain words, without judging it.
Return JSON only: {"summary": "3-5 sentences", "areas": ["a part that deserves a close look, and why (one line)"]}
Give at most 4 areas; none if nothing stands out. Never invent behaviour the diff doesn't show."""

PROMPT_VERSION = "3"  # 3: repo conventions, severity by impact, the existing discussion used  # 2: no guessing from names, evidence quotes, findings checked against the code
WATCH_DAYS_AFTER_CLOSE = 3
REPLY_SYSTEM = """You help a senior engineering leader respond quickly to replies on their pull request review comments.
Write the reviewer's reply: short, direct, professional, in their voice. Use the private context to decide the position,
but never quote or mention private notes, 1:1s, transcripts, chats or emails, or who said what in them.
Return JSON only: {"reply": "text to post", "rationale": "private: why, citing [S#] sources"}"""


THREAD_SYSTEM = """You follow up on code review comments for a senior engineering leader. For one comment thread you get
their comment, everything said since, the thread's status, and the current code at that spot in the pull request.
Decide what the thread needs from them now:
- "resolved": their point was addressed (the code shows the change, or the answer is reasonable) or no longer applies.
- "check": the author says it's done or changed, but the code shown doesn't clearly confirm it, or it needs their eyes.
- "reply": there is a question, pushback, disagreement or partial answer they should respond to.
Judge from the code when it is given: say whether it shows the fix. Be concrete and brief.
Return JSON only: {"verdict": "resolved|check|reply", "reason": "one or two sentences", "evidence": "a short quote of the relevant code or reply, or null"}"""
PR_LINK = re.compile(r"https://(?:github\.com/[\w.\-]+/[\w.\-]+/pull/\d+|dev\.azure\.com/[^\s)\]]+?/pullrequest/\d+"
                     r"|[\w\-]+\.visualstudio\.com/[^\s)\]]+?/pullrequest/\d+)")
CHAT_MSG = re.compile(r"^(\d\d:\d\d) ([^:]{1,80}): (.*)$")
TAG_DAYS = 14  # how far back chats are read for PRs you were tagged on
RESOLVED_STATES = {"fixed", "closed", "wontfix", "bydesign", "resolved"}


VERIFY_SYSTEM = """You check one finding from an automated code review against the actual code before a senior
engineer sees it. The first reviewer saw only the diff with a few lines around each change, so it may have guessed
what a variable holds, what a function does or the order things run in from their names.
You get the finding and the real code at the pull request's latest commit: a window around the flagged line, every
line in that file that uses the names the finding relies on, and definitions of those names from the PR's other
changed files.
Question: does the problem the finding describes actually exist in this code?
- "yes": the code shown proves the problem is real.
- "no": the code shown contradicts the finding (for example the variable holds something else, things run in a
  different order, the value is set elsewhere, or the failing path can't happen). The finding is wrong.
- "unsure": the code shown is not enough to tell either way.
Work it out in "reason" first, citing the line numbers you relied on as path:line, then answer. If the problem is real, also judge
its impact from the code: what actually happens when it occurs (fallbacks, retries, overall deadlines, who notices, is
data lost). If that makes it less serious than claimed, give the lower severity (minor when it degrades but stays safe).
Write exactly one JSON object.
Return JSON only: {"reason": "one to three sentences citing lines", "problem_exists": "yes|no|unsure",
"severity": "blocker|major|minor|nit|question, or null to keep it"}"""
CODE_NAME = re.compile(r"`([^`\n]{2,100})`|\b([A-Za-z_][A-Za-z0-9_]*(?:_[A-Za-z0-9_]+|[a-z][A-Z][A-Za-z0-9_]*))\b")
DEFINES = r"(\b(def|class|function|func|fn|interface|struct|enum|type|void|public|private|protected|internal|static|async|const|let|var)\b[^\n]*\b{n}\b|^\s*{n}\s*[:=])"
VERIFY_FILE_CHARS = 45_000
NEAR_LINES = 20  # existing comments this close to a finding's line are compared with it
DUPLICATE_SYSTEM = """You compare one new code review finding with comments already on the pull request. Is the
finding the same point as one of them (the same problem, not merely the same area)? Return JSON only:
{"reason": "one sentence", "same_as": <the number of the matching comment, or null>}"""
STOPWORDS = set("the a an and or of to in on for is are be it this that with as at by from not no but if then when "
                "should would could can will may might must there their they them we you your our".split())
VERIFY_OTHER_CHARS = 15_000


def _code_names(text: str) -> list[str]:
    """Identifiers a finding relies on: every name inside backticks (so `f(df_fe)` gives f and df_fe), and
    snake_case or camelCase words elsewhere."""
    out = []
    skip = {"the", "this", "that", "none", "null", "true", "false", "self", "py", "cs", "js", "ts", "json", "yaml"}

    def add(name):
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{2,}", name) and name not in out and name.lower() not in skip:
            out.append(name)

    for m in CODE_NAME.finditer(text or ""):
        if m.group(1):
            if re.fullmatch(r"[\w./\-]+\.[A-Za-z]{1,5}", m.group(1).strip()):
                continue  # a file name, e.g. `score.py`
            for name in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", m.group(1)):
                add(name)
        else:
            add(m.group(2))
    return out[:12]


def _windows(lines: list[str], at: int | None, names: list[str], budget: int, around: int = 60) -> str:
    """Numbered excerpts: around the flagged line, every use of the names, and longer windows at their definitions."""
    ranges = []
    if at:
        ranges.append((at - around, at + around))
    for n in names:
        rx, defs = re.compile(rf"\b{re.escape(n)}\b"), re.compile(DEFINES.replace("{n}", re.escape(n)))
        hits = [i + 1 for i, l in enumerate(lines) if rx.search(l)]
        for i in hits[:30]:
            ranges.append((i - 3, i + 3))
            if defs.search(lines[i - 1]):
                ranges.append((i - 2, i + 30))
    if not ranges:
        ranges = [(1, 150)]
    merged = []
    for lo, hi in sorted((max(1, lo), min(len(lines), hi)) for lo, hi in ranges):
        if merged and lo <= merged[-1][1] + 2:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    parts, used = [], 0
    for lo, hi in merged:
        chunk = "\n".join(f"{n:>6}  {lines[n - 1]}" for n in range(lo, hi + 1))
        if used + len(chunk) > budget:
            parts.append("      … (more omitted)")
            break
        used += len(chunk)
        parts.append(chunk)
    return "\n      …\n".join(parts)


# the groups of sources a review can search, by result kind (code is looked up separately)
SOURCE_GROUPS = {"notes": ("note", "one_on_one", "todo", "meeting", "transcript"),
                 "messages": ("chat", "email"),
                 "work": ("page", "work_item", "pull_request", "document")}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z_][a-z0-9_]{2,}", (text or "").lower()) if w not in STOPWORDS}


def _nearby_comments(f: dict, comments: list[dict]) -> list[dict]:
    """Existing comments that could be the same point as a finding: on the same file within NEAR_LINES lines (or
    anywhere in that file when either has no line), or for a general finding, comments sharing enough key words."""
    out = []
    mine = _words(" ".join([f.get("title", ""), f.get("comment", "")]))
    for c in comments:
        if f.get("file") and c.get("path") == f["file"]:
            if not f.get("line") or not c.get("line") or abs(int(c["line"]) - int(f["line"])) <= NEAR_LINES:
                out.append(c)
        elif not f.get("file") and mine:
            theirs = _words(c.get("text", ""))
            if theirs and len(mine & theirs) / len(mine | theirs) >= 0.15:
                out.append(c)
    return out[:6]


VERDICTS = {"approved": "approved", "changes_requested": "changes requested", "commented": "commented"}


def clean_outcome(o: dict) -> dict:
    """A review done outside Priority Hub, as a tool reports it: checked and cut to size. Raises ReviewError.
    {by, verdict: approved|changes_requested|commented, summary, risk: low|medium|high|"", notes,
     findings: [{severity, title, comment, file, line, rationale}]}"""
    if not isinstance(o, dict):
        raise ReviewError("the outcome must be an object")
    s = lambda k, n: o.get(k).strip()[:n] if isinstance(o.get(k), str) else ""
    verdict, risk = s("verdict", 40), s("risk", 10).lower()
    if verdict not in VERDICTS:
        raise ReviewError("verdict must be approved, changes_requested or commented")
    if risk not in ("", "low", "medium", "high"):
        raise ReviewError("risk must be low, medium or high")
    found = o.get("findings") or []
    if not isinstance(found, list) or len(found) > 50:
        raise ReviewError("findings must be a list of at most 50")
    findings = []
    for i, f in enumerate(found):
        if not isinstance(f, dict):
            raise ReviewError("each finding must be an object")
        t = lambda k, n: f.get(k).strip()[:n] if isinstance(f.get(k), str) else ""
        sev = t("severity", 20).lower() or "minor"
        if sev not in SEVERITIES:
            raise ReviewError(f"severity must be one of {', '.join(SEVERITIES)}")
        if not t("comment", 1):
            raise ReviewError("each finding needs a comment")
        line = f.get("line")
        findings.append({"id": f"x{i + 1}", "severity": sev, "title": t("title", 200), "comment": t("comment", 4000),
                         "file": t("file", 500) or None,
                         "line": line if isinstance(line, int) and not isinstance(line, bool) and line > 0 else None,
                         "rationale": t("rationale", 4000)})
    return {"external": True, "by": s("by", 60) or "someone", "verdict": verdict, "summary": s("summary", 4000),
            "risk": risk, "notes": s("notes", 8000), "findings": findings}


def outcome_label(res: dict | None) -> str:
    """Shown on the review's card: who reviewed it and the verdict."""
    return f"{res['by']} · {VERDICTS[res['verdict']]}" if res else ""


class ReviewError(Exception):
    pass


# ---------------------------------------------------------------- PR references

def parse_pr(ref: str) -> dict:
    """GitHub: https://github.com/o/r/pull/12 or o/r#12. Azure DevOps: https://dev.azure.com/org/project/_git/repo/
    pullrequest/34 (or https://org.visualstudio.com/project/_git/repo/pullrequest/34)."""
    ref = (ref or "").strip()
    m = re.match(r"https?://([^/]+)/([^/]+)/([^/]+)/pull/(\d+)", ref)
    if m and "dev.azure.com" not in m.group(1) and "visualstudio.com" not in m.group(1):
        return {"host": "github", "web_host": m.group(1), "owner": m.group(2), "repo": m.group(3),
                "number": int(m.group(4)), "key": f"github:{m.group(2)}/{m.group(3)}"}
    m = re.match(r"^([\w.\-]+)/([\w.\-]+)#(\d+)$", ref)
    if m:
        return {"host": "github", "web_host": "github.com", "owner": m.group(1), "repo": m.group(2),
                "number": int(m.group(3)), "key": f"github:{m.group(1)}/{m.group(2)}"}
    m = re.match(r"https?://dev\.azure\.com/([^/]+)/([^/]+)/_git/([^/]+)/pullrequest/(\d+)", ref, re.I)
    if m:
        org, project, repo = (urllib.parse.unquote(x) for x in m.group(1, 2, 3))
        return {"host": "ado", "org": org, "project": project, "repo": repo, "number": int(m.group(4)),
                "key": f"ado:{org}/{project}/{repo}"}
    m = re.match(r"https?://([^.]+)\.visualstudio\.com/([^/]+)/_git/([^/]+)/pullrequest/(\d+)", ref, re.I)
    if m:
        org, project, repo = m.group(1), urllib.parse.unquote(m.group(2)), urllib.parse.unquote(m.group(3))
        return {"host": "ado", "org": org, "project": project, "repo": repo, "number": int(m.group(4)),
                "key": f"ado:{org}/{project}/{repo}"}
    raise ReviewError("Paste a pull request link: https://github.com/owner/repo/pull/12, owner/repo#12, or "
                      "https://dev.azure.com/org/project/_git/repo/pullrequest/34")


# ---------------------------------------------------------------- diffs with line numbers

def _try_parse(url: str) -> dict | None:
    try:
        return parse_pr(url)
    except ReviewError:
        return None


def number_patch(patch: str) -> tuple[str, set[int]]:
    """A unified diff hunk text -> the same text with right-side (new file) line numbers, and the set of right-side
    lines a comment can be attached to (added and context lines)."""
    out, valid, right = [], set(), 0
    for line in patch.splitlines():
        m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if m:
            right = int(m.group(1))
            out.append(line)
            continue
        if line.startswith("-"):
            out.append(f"      {line}")
        elif line.startswith("+"):
            out.append(f"{right:>5} {line}")
            valid.add(right)
            right += 1
        else:
            out.append(f"{right:>5} {line}")
            valid.add(right)
            right += 1
    return "\n".join(out), valid


def unified(old: str, new: str, path: str) -> str:
    return "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{path}", f"b/{path}", n=3))


# ---------------------------------------------------------------- hosts

class GitHub:
    def __init__(self, settings: dict, secrets: dict):
        self.api = (settings.get("api_url") or "https://api.github.com").rstrip("/")
        token = secrets.get("token")
        if not token:
            raise ReviewError("the github connector has no token")
        self.h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                  "X-GitHub-Api-Version": "2022-11-28"}

    def _get(self, client, path, **params):
        r = client.get(f"{self.api}{path}", headers=self.h, params=params or None)
        if r.status_code >= 400:
            raise ReviewError(f"GitHub {r.status_code} for {path}: {r.text[:200]}")
        return r.json()

    def fetch(self, client, ref) -> dict:
        base = f"/repos/{ref['owner']}/{ref['repo']}"
        pr = self._get(client, f"{base}/pulls/{ref['number']}")
        files = []
        for page in range(1, 5):
            batch = self._get(client, f"{base}/pulls/{ref['number']}/files", per_page=100, page=page)
            files += batch
            if len(batch) < 100:
                break
        dated, threads = [], {}
        for c in self._get(client, f"{base}/issues/{ref['number']}/comments", per_page=100):
            if is_bot(c.get("user")):
                dated.append((c.get("created_at", ""), f"{c['user']['login']} (conversation): {bot_line(c.get('body'))}"))
                continue
            dated.append((c.get("created_at", ""), f"{c['user']['login']} (conversation): {comment_text(c.get('body'))}"))
            threads[f"ic:{c['id']}"] = {"thread": f"ic:{c['id']}", "author": c["user"]["login"], "path": None,
                                        "line": None, "status": "", "text": c.get("body") or "", "url": c.get("html_url", "")}
        for c in self._get(client, f"{base}/pulls/{ref['number']}/comments", per_page=100):
            where = f"{c.get('path')}:{c.get('line') or c.get('original_line') or ''}"
            thread = f"reply in thread {c['in_reply_to_id']}" if c.get("in_reply_to_id") else f"thread {c['id']}"
            body = bot_line(c.get("body")) if is_bot(c.get("user")) else comment_text(c.get("body"))
            dated.append((c.get("created_at", ""), f"{c['user']['login']} on {where} ({thread}): {body}"))
            key = str(c.get("in_reply_to_id") or c["id"])
            if key in threads:
                threads[key]["text"] += f"\n{c['user']['login']}: {c.get('body') or ''}"
            else:
                threads[key] = {"thread": key, "author": c["user"]["login"], "path": c.get("path"),
                                "line": c.get("line") or c.get("original_line"), "status": "",
                                "text": c.get("body") or "", "url": c.get("html_url", "")}
        try:
            verdicts = self._get(client, f"{base}/pulls/{ref['number']}/reviews", per_page=100)
        except ReviewError:
            verdicts = []  # reviewers' verdicts are a nice-to-have
        for rv_ in verdicts:
            state = rv_.get("state", "")
            if state in ("PENDING", "") or (state == "COMMENTED" and not (rv_.get("body") or "").strip()):
                continue
            verdict = {"APPROVED": "approved", "CHANGES_REQUESTED": "requested changes",
                       "DISMISSED": "review dismissed", "COMMENTED": "commented"}.get(state, state.lower())
            dated.append((rv_.get("submitted_at", ""), f"{(rv_.get('user') or {}).get('login', '')} {verdict}"
                                                       + (f": {comment_text(rv_['body'])}" if (rv_.get("body") or "").strip()
                                                          else "")))
        discussion = [f"[{when[:10]}] {text}" for when, text in sorted(dated)]
        return {
            "title": pr.get("title", ""), "description": pr.get("body") or "", "author": pr["user"]["login"],
            "url": pr.get("html_url", ""), "source_branch": pr["head"]["ref"], "target_branch": pr["base"]["ref"],
            "head_commit": pr["head"]["sha"], "state": "merged" if pr.get("merged") else pr.get("state", ""),
            "files": [{"path": f["filename"], "status": f.get("status", ""), "patch": f.get("patch") or "",
                       "additions": f.get("additions", 0), "deletions": f.get("deletions", 0)} for f in files],
            "discussion": discussion, "work_items": [], "comments": list(threads.values()),
        }

    def post(self, client, ref, pr: dict, body: str, comments: list[dict]) -> dict:
        """Post one review. Returns {"url", "review_id", "refs": [one per comment: {"kind", "id", "url"}]}."""
        url = f"{self.api}/repos/{ref['owner']}/{ref['repo']}/pulls/{ref['number']}/reviews"
        inline_idx = [i for i, c in enumerate(comments) if c.get("file") and c.get("line")]
        general_idx = [i for i in range(len(comments)) if i not in inline_idx]
        text = body + "".join(f"\n\n{_general(comments[i])}" for i in general_idx)
        payload = {"commit_id": pr["head_commit"], "event": "COMMENT", "body": text.strip(),
                   "comments": [{"path": comments[i]["file"], "line": comments[i]["line"], "side": "RIGHT",
                                 "body": comments[i]["comment"]} for i in inline_idx]}
        r = client.post(url, headers=self.h, json=payload)
        fallback = False
        if r.status_code == 422 and inline_idx:
            # a line GitHub doesn't accept as part of the diff: post everything in the review body instead
            fallback = True
            payload = {"commit_id": pr["head_commit"], "event": "COMMENT",
                       "body": (body + "".join(f"\n\n{_general(c)}" for c in comments)).strip(), "comments": []}
            r = client.post(url, headers=self.h, json=payload)
        if r.status_code >= 400:
            raise ReviewError(f"GitHub refused the review ({r.status_code}): {r.text[:300]}. Does the token have "
                              "Pull requests: read and write?")
        review = r.json()
        review_url, review_id = review.get("html_url", ""), review.get("id")
        refs = [{"kind": "review_body", "id": review_id, "url": review_url} for _ in comments]
        if not fallback and inline_idx and review_id:
            made = self._get(client, f"/repos/{ref['owner']}/{ref['repo']}/pulls/{ref['number']}/reviews/"
                                     f"{review_id}/comments", per_page=100)
            for i, m in zip(inline_idx, sorted(made, key=lambda x: x.get("id", 0))):
                refs[i] = {"kind": "review_comment", "id": m["id"], "url": m.get("html_url", review_url)}
        return {"url": review_url, "review_id": review_id, "refs": refs}

    def me(self, client) -> dict:
        u = self._get(client, "/user")
        return {"id": str(u.get("id")), "login": u.get("login", ""), "name": u.get("name") or u.get("login", "")}

    def poll(self, client, ref, since_iso: str | None) -> dict:
        """PR state plus comments updated since a time: review comments and conversation comments."""
        base = f"/repos/{ref['owner']}/{ref['repo']}"
        pr = self._get(client, f"{base}/pulls/{ref['number']}")
        params = {"per_page": 100, **({"since": since_iso} if since_iso else {})}
        review_comments = []
        for page in range(1, 6):  # all of them: a thread's opening comment may be older than the last check
            batch = self._get(client, f"{base}/pulls/{ref['number']}/comments", per_page=100, page=page)
            review_comments += batch
            if len(batch) < 100:
                break
        issue_comments = self._get(client, f"{base}/issues/{ref['number']}/comments", **params)
        try:
            reviews = self._get(client, f"{base}/pulls/{ref['number']}/reviews", per_page=100)
        except ReviewError:
            reviews = []
        out = []
        for rv_ in reviews:
            if rv_.get("state") == "PENDING" or not (rv_.get("body") or "").strip():
                continue
            out.append({"id": f"rv:{rv_['id']}", "raw_id": rv_["id"], "kind": "review_body",
                        "author": (rv_.get("user") or {}).get("login", ""),
                        "author_id": str((rv_.get("user") or {}).get("id")), "body": rv_.get("body") or "",
                        "url": rv_.get("html_url", ""), "created": rv_.get("submitted_at", ""), "in_reply_to": None})
        for c in review_comments:
            out.append({"id": f"rc:{c['id']}", "raw_id": c["id"], "kind": "review_comment",
                        "author": c["user"]["login"], "author_id": str(c["user"].get("id")), "body": c.get("body") or "",
                        "url": c.get("html_url", ""), "created": c.get("created_at", ""),
                        "in_reply_to": c.get("in_reply_to_id"), "path": c.get("path"), "line": c.get("line"),
                        "thread_key": str(c.get("in_reply_to_id") or c["id"])})
        for c in issue_comments:
            if is_bot(c.get("user")):
                continue  # CI plans and reports: not news
            out.append({"id": f"ic:{c['id']}", "raw_id": c["id"], "kind": "issue_comment",
                        "author": c["user"]["login"], "author_id": str(c["user"].get("id")), "body": c.get("body") or "",
                        "url": c.get("html_url", ""), "created": c.get("created_at", ""), "in_reply_to": None})
        state = "merged" if pr.get("merged") else pr.get("state", "")
        return {"state": state, "comments": out, "threads": [], "head": (pr.get("head") or {}).get("sha", "")}

    def review_requests(self, client, orgs: list[str]) -> list[dict]:
        """Open PRs where your review is requested from you personally (not only through a team). GitHub clears the
        request once you've reviewed."""
        base = "is:pr is:open user-review-requested:@me archived:false"
        found = {}
        for query in ([f"{base} org:{o}" for o in orgs] if orgs else [base]):
            for it in self._get(client, "/search/issues", q=query, per_page=100, sort="created",
                                order="asc").get("items", []):
                if it.get("state") == "open":
                    found[it["html_url"]] = it
        return [{"host": "github", "repo": it["repository_url"].split("/repos/", 1)[-1], "number": it["number"],
                 "title": it.get("title", ""), "url": url, "author": (it.get("user") or {}).get("login", ""),
                 "created": it.get("created_at", ""), "draft": bool(it.get("draft")), "required": None}
                for url, it in found.items()]

    def my_prs(self, client, orgs: list[str], limit: int = 25) -> list[dict]:
        """Your open pull requests with their reviews, comments since your last reply, checks and conflicts."""
        me = self.me(client)
        ids = {me["login"], str(me["id"])}
        is_me = lambda who: who in ids
        found = {}
        base_q = "is:pr is:open author:@me archived:false"
        for query in ([f"{base_q} org:{o}" for o in orgs] if orgs else [base_q]):
            for it in self._get(client, "/search/issues", q=query, per_page=50, sort="updated",
                                order="desc").get("items", []):
                found[it["html_url"]] = it
        out = []
        for url, it in list(found.items())[:limit]:
            repo = it["repository_url"].split("/repos/", 1)[-1]
            base = f"/repos/{repo}"
            n = it["number"]
            pr = self._get(client, f"{base}/pulls/{n}")
            states = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes", "DISMISSED": "dismissed"}
            reviews = self._get(client, f"{base}/pulls/{n}/reviews", per_page=100)
            votes = [{"who": (r.get("user") or {}).get("login", ""), "state": states[r["state"]], "at": r.get("submitted_at", "")}
                     for r in reviews if r.get("state") in states and not is_bot(r.get("user"))]
            comments = []
            for c in (self._get(client, f"{base}/issues/{n}/comments", per_page=100)
                      + self._get(client, f"{base}/pulls/{n}/comments", per_page=100)):
                if not is_bot(c.get("user")):
                    comments.append({"who": c["user"]["login"], "at": c.get("created_at", ""), "body": c.get("body") or "",
                                     "url": c.get("html_url", "")})
            for r in reviews:  # a review's summary is a comment too
                if (r.get("body") or "").strip() and r.get("state") != "PENDING" and not is_bot(r.get("user")):
                    comments.append({"who": (r.get("user") or {}).get("login", ""), "at": r.get("submitted_at", ""),
                                     "body": r["body"], "url": r.get("html_url", "")})
            checks = None
            try:
                runs = self._get(client, f"{base}/commits/{pr['head']['sha']}/check-runs", per_page=100).get("check_runs", [])
                checks = {"failed": [r["name"] for r in runs if r.get("conclusion") in ("failure", "timed_out", "action_required")],
                          "pending": sum(1 for r in runs if r.get("status") != "completed"), "total": len(runs)}
            except (ReviewError, KeyError):
                pass  # the token may not read checks
            waiting = {u.get("login", "") for u in pr.get("requested_reviewers") or []}
            out.append(pr_status({"host": "github", "repo": repo, "number": n, "title": pr.get("title", ""), "url": url,
                                  "created": pr.get("created_at", ""), "draft": bool(pr.get("draft"))},
                                 votes, comments, is_me, checks, pr.get("mergeable_state") == "dirty", waiting))
        return out

    def open_for_me(self, client, ref) -> dict | None:
        """The PR if it's open, you didn't open it, and you haven't reviewed it yet; otherwise None."""
        me = self.me(client)["login"]
        base = f"/repos/{ref['owner']}/{ref['repo']}/pulls/{ref['number']}"
        pr = self._get(client, base)
        if pr.get("state") != "open" or pr.get("merged") or (pr.get("user") or {}).get("login") == me:
            return None
        reviews = self._get(client, f"{base}/reviews", per_page=100)
        if any((r.get("user") or {}).get("login") == me and r.get("state") != "PENDING" for r in reviews):
            return None
        return {"host": "github", "repo": f"{ref['owner']}/{ref['repo']}", "number": ref["number"],
                "title": pr.get("title", ""), "url": pr.get("html_url", ""), "author": (pr.get("user") or {}).get("login", ""),
                "created": pr.get("created_at", ""), "draft": bool(pr.get("draft")), "required": None}

    def file_text(self, client, ref, path: str, commit: str) -> str:
        r = client.get(f"{self.api}/repos/{ref['owner']}/{ref['repo']}/contents/{urllib.parse.quote(path)}",
                       headers={**self.h, "Accept": "application/vnd.github.raw"}, params={"ref": commit})
        return r.text if r.status_code < 400 and "\x00" not in r.text[:2000] else ""

    def reply(self, client, ref, event: dict, text: str) -> dict:
        base = f"{self.api}/repos/{ref['owner']}/{ref['repo']}"
        if event.get("kind") == "review_comment":
            root = event.get("in_reply_to") or event["raw_id"]
            r = client.post(f"{base}/pulls/{ref['number']}/comments/{root}/replies", headers=self.h, json={"body": text})
        else:
            r = client.post(f"{base}/issues/{ref['number']}/comments", headers=self.h, json={"body": text})
        if r.status_code >= 400:
            raise ReviewError(f"GitHub refused the reply ({r.status_code}): {r.text[:300]}")
        return {"id": r.json().get("id"), "url": r.json().get("html_url", "")}


class AzureDevOps:
    API = "7.1"

    def __init__(self, settings: dict, secrets: dict):
        pat = secrets.get("pat")
        if not pat:
            raise ReviewError("the azure_devops connector has no personal access token")
        import base64
        self.h = {"Authorization": "Basic " + base64.b64encode(f":{pat}".encode()).decode()}
        self.org_url = (settings.get("org_url") or "").rstrip("/")

    def _base(self, ref) -> str:
        org = self.org_url or f"https://dev.azure.com/{ref['org']}"
        return (f"{org}/{urllib.parse.quote(ref['project'])}/_apis/git/repositories/"
                f"{urllib.parse.quote(ref['repo'])}")

    def _get(self, client, url, raw=False, **params):
        r = client.get(url, headers=self.h, params={"api-version": self.API, **params})
        if r.status_code >= 400:
            raise ReviewError(f"Azure DevOps {r.status_code} for {url.split('/_apis/')[-1]}: {r.text[:200]}")
        return r.text if raw else r.json()

    def fetch(self, client, ref) -> dict:
        base = self._base(ref)
        pr = self._get(client, f"{base}/pullRequests/{ref['number']}")
        src = (pr.get("lastMergeSourceCommit") or {}).get("commitId")
        dst = (pr.get("lastMergeTargetCommit") or {}).get("commitId")
        iterations = self._get(client, f"{base}/pullRequests/{ref['number']}/iterations").get("value", [])
        changes = []
        if iterations:
            it = iterations[-1]["id"]
            changes = self._get(client, f"{base}/pullRequests/{ref['number']}/iterations/{it}/changes",
                                **{"$top": "500"}).get("changeEntries", [])
        files = []
        for ch in changes[:MAX_FILES]:
            item = ch.get("item") or {}
            path = (item.get("path") or "").lstrip("/")
            if not path or item.get("isFolder"):
                continue
            kind = str(ch.get("changeType", ""))
            old = "" if "add" in kind else self._content(client, base, path, dst)
            new = "" if "delete" in kind else self._content(client, base, path, src)
            files.append({"path": path, "status": kind, "patch": unified(old or "", new or "", path)[:MAX_FILE_DIFF_CHARS * 2]})
        threads = self._get(client, f"{base}/pullRequests/{ref['number']}/threads").get("value", [])
        dated, existing = [], []
        for t in threads:
            tctx = t.get("threadContext") or {}
            where = tctx.get("filePath", "").lstrip("/")
            line = (tctx.get("rightFileStart") or tctx.get("leftFileStart") or {}).get("line")
            status = t.get("status") or "active"
            texts = [c for c in t.get("comments", []) if c.get("commentType") in ("text", 1) and not c.get("isDeleted")]
            if texts:
                existing.append({"thread": str(t["id"]), "author": (texts[0].get("author") or {}).get("displayName", ""),
                                 "path": where or None, "line": line, "status": status, "url": "",
                                 "text": "\n".join(f"{(c.get('author') or {}).get('displayName', '')}: "
                                                   f"{c.get('content') or ''}" for c in texts)[:3000]})
            for c in t.get("comments", []):
                if c.get("commentType") == "text" or c.get("commentType") == 1:
                    dated.append((c.get("publishedDate", ""),
                                  f"{(c.get('author') or {}).get('displayName', '')}"
                                  f"{' on ' + where + (':' + str(line) if line else '') if where else ''}"
                                  f" (thread {t['id']}, {status}): {comment_text(c.get('content'))}"))
        for v in pr.get("reviewers") or []:
            vote = {10: "approved", 5: "approved with suggestions", -5: "is waiting for the author",
                    -10: "rejected"}.get(v.get("vote", 0))
            if vote:
                dated.append(("", f"{v.get('displayName', '')} {vote} (current vote)"))
        discussion = [f"[{when[:10]}] {text}" if when else text for when, text in sorted(dated)]
        work_items = []
        refs = self._get(client, f"{base}/pullRequests/{ref['number']}/workitems").get("value", [])
        if refs:
            org = self.org_url or f"https://dev.azure.com/{ref['org']}"
            ids = ",".join(str(w["id"]) for w in refs[:20])
            wi = self._get(client, f"{org}/_apis/wit/workitems", ids=ids,
                           fields="System.Title,System.Description,Microsoft.VSTS.Common.AcceptanceCriteria")
            for w in wi.get("value", []):
                f = w.get("fields", {})
                work_items.append(f"#{w['id']} {f.get('System.Title', '')}\n{_strip_html(f.get('System.Description') or '')}"
                                  f"\n{_strip_html(f.get('Microsoft.VSTS.Common.AcceptanceCriteria') or '')}".strip())
        return {
            "title": pr.get("title", ""), "description": pr.get("description") or "",
            "author": (pr.get("createdBy") or {}).get("displayName", ""),
            "url": f"{self.org_url or 'https://dev.azure.com/' + ref['org']}/{urllib.parse.quote(ref['project'])}/_git/"
                   f"{urllib.parse.quote(ref['repo'])}/pullrequest/{ref['number']}",
            "source_branch": (pr.get("sourceRefName") or "").replace("refs/heads/", ""),
            "target_branch": (pr.get("targetRefName") or "").replace("refs/heads/", ""),
            "head_commit": src or "", "state": pr.get("status", ""), "files": files, "discussion": discussion,
            "work_items": work_items, "comments": existing,
        }

    def _content(self, client, base, path, commit) -> str:
        if not commit:
            return ""
        r = client.get(f"{base}/items", headers=self.h, params={
            "path": "/" + path, "versionDescriptor.version": commit, "versionDescriptor.versionType": "commit",
            "includeContent": "true", "$format": "text", "api-version": self.API})
        if r.status_code == 404:
            return ""
        if r.status_code >= 400:
            raise ReviewError(f"Azure DevOps {r.status_code} reading {path}")
        return r.text if "\x00" not in r.text[:2000] else ""

    def post(self, client, ref, pr: dict, body: str, comments: list[dict]) -> dict:
        url = f"{self._base(ref)}/pullRequests/{ref['number']}/threads"
        refs, overall = [], None
        items = ([{"comment": body, "_overall": True}] if body.strip() else []) + comments
        for c in items:
            thread = {"comments": [{"parentCommentId": 0, "content": c["comment"], "commentType": 1}],
                      "status": "active"}
            if c.get("file") and c.get("line"):
                thread["threadContext"] = {"filePath": "/" + c["file"],
                                           "rightFileStart": {"line": c["line"], "offset": 1},
                                           "rightFileEnd": {"line": c["line"], "offset": 1}}
            r = client.post(url, headers=self.h, params={"api-version": self.API}, json=thread)
            if r.status_code >= 400:
                raise ReviewError(f"Azure DevOps refused a comment ({r.status_code}): {r.text[:300]}. Does the token "
                                  f"have Code: read and write? {len(refs)} comment(s) were posted before this.")
            ref_ = {"kind": "thread", "id": r.json().get("id"), "url": pr["url"]}
            if c.get("_overall"):
                overall = ref_
            else:
                refs.append(ref_)
        return {"url": pr["url"], "overall": overall, "refs": refs}

    def me(self, client) -> dict:
        org = self.org_url or ""
        r = self._get(client, f"{org}/_apis/connectionData", **{"api-version": "7.1-preview"})
        u = r.get("authenticatedUser") or {}
        return {"id": u.get("id", ""), "login": u.get("providerDisplayName", ""), "name": u.get("providerDisplayName", "")}

    def poll(self, client, ref, since_iso: str | None) -> dict:
        base = f"{self._base(ref)}/pullRequests/{ref['number']}"
        pr = self._get(client, base)
        threads = self._get(client, f"{base}/threads").get("value", [])
        comments, thread_states = [], []
        for t in threads:
            tctx = t.get("threadContext") or {}
            line = (tctx.get("rightFileStart") or tctx.get("leftFileStart") or {}).get("line")
            thread_states.append({"id": t["id"], "status": t.get("status", ""),
                                  "path": tctx.get("filePath", "").lstrip("/"), "line": line})
            for c in t.get("comments", []):
                if c.get("commentType") not in ("text", 1) or c.get("isDeleted"):
                    continue
                comments.append({"id": f"t:{t['id']}:{c['id']}", "raw_id": c["id"], "thread": t["id"],
                                 "kind": "thread_comment", "author": (c.get("author") or {}).get("displayName", ""),
                                 "author_id": (c.get("author") or {}).get("id", ""), "body": c.get("content") or "",
                                 "url": "", "created": c.get("publishedDate", ""),
                                 "in_reply_to": t["id"] if c.get("parentCommentId") else None,
                                 "path": tctx.get("filePath", "").lstrip("/") or None, "line": line,
                                 "thread_key": str(t["id"])})
        return {"state": pr.get("status", ""), "comments": comments, "threads": thread_states,
                "head": (pr.get("lastMergeSourceCommit") or {}).get("commitId", "")}

    def file_text(self, client, ref, path: str, commit: str) -> str:
        return self._content(client, self._base(ref), path, commit)

    def review_requests(self, client) -> list[dict]:
        if not self.org_url:
            raise ReviewError("the azure_devops connector has no org_url")
        me = self.me(client)["id"]
        r = self._get(client, f"{self.org_url}/_apis/git/pullrequests", **{
            "searchCriteria.reviewerId": me, "searchCriteria.status": "active", "$top": "500"})
        out = []
        for pr in r.get("value", []):
            if pr.get("status") != "active" or (pr.get("createdBy") or {}).get("id") == me:
                continue
            mine = next((v for v in pr.get("reviewers") or [] if v.get("id") == me), None)
            if not mine or mine.get("vote", 0) != 0 or mine.get("hasDeclined"):
                continue  # only through a group, already voted, or declined
            repo = pr.get("repository") or {}
            project = (repo.get("project") or {}).get("name", "")
            url = (f"{self.org_url}/{urllib.parse.quote(project)}/_git/{urllib.parse.quote(repo.get('name', ''))}"
                   f"/pullrequest/{pr['pullRequestId']}")
            out.append({"host": "ado", "repo": f"{project}/{repo.get('name', '')}", "number": pr["pullRequestId"],
                        "title": pr.get("title", ""), "url": url,
                        "author": (pr.get("createdBy") or {}).get("displayName", ""),
                        "created": pr.get("creationDate", ""), "draft": bool(pr.get("isDraft")),
                        "required": bool(mine.get("isRequired"))})
        return out

    def my_prs(self, client, limit: int = 25) -> list[dict]:
        """Your active pull requests with reviewer votes, comments since your last reply and merge conflicts."""
        if not self.org_url:
            raise ReviewError("the azure_devops connector has no org_url")
        me = self.me(client)
        is_me = lambda who: who in {me["id"], me["name"]}
        r = self._get(client, f"{self.org_url}/_apis/git/pullrequests", **{
            "searchCriteria.creatorId": me["id"], "searchCriteria.status": "active", "$top": "100"})
        out = []
        for pr in r.get("value", [])[:limit]:
            repo = pr.get("repository") or {}
            project = (repo.get("project") or {}).get("name", "")
            ref = {"org": "", "project": project, "repo": repo.get("name", "")}
            url = (f"{self.org_url}/{urllib.parse.quote(project)}/_git/{urllib.parse.quote(repo.get('name', ''))}"
                   f"/pullrequest/{pr['pullRequestId']}")
            states = {10: "approved", 5: "approved", -5: "waiting", -10: "rejected"}
            votes = [{"who": v.get("displayName", ""), "state": states[v["vote"]], "at": ""}
                     for v in pr.get("reviewers") or [] if v.get("vote") in states and not v.get("isContainer")]
            comments = []
            threads = self._get(client, f"{self._base(ref)}/pullRequests/{pr['pullRequestId']}/threads").get("value", [])
            for t in threads:
                for c in t.get("comments", []):
                    if c.get("commentType") not in ("text", 1) or c.get("isDeleted"):
                        continue
                    a = c.get("author") or {}
                    if "build service" in (a.get("displayName") or "").lower():
                        continue
                    comments.append({"who": a.get("id") if a.get("id") == me["id"] else a.get("displayName", ""),
                                     "at": c.get("publishedDate", ""), "body": c.get("content") or "", "url": url})
            out.append(pr_status({"host": "ado", "repo": f"{project}/{repo.get('name', '')}", "number": pr["pullRequestId"],
                                  "title": pr.get("title", ""), "url": url, "created": pr.get("creationDate", ""),
                                  "draft": bool(pr.get("isDraft"))},
                                 votes, comments, is_me, None, pr.get("mergeStatus") == "conflicts"))
        return out

    def open_for_me(self, client, ref) -> dict | None:
        """The PR if it's active, you didn't create it, and you haven't voted or declined; otherwise None."""
        me = self.me(client)["id"]
        pr = self._get(client, f"{self._base(ref)}/pullRequests/{ref['number']}")
        if pr.get("status") != "active" or (pr.get("createdBy") or {}).get("id") == me:
            return None
        mine = next((v for v in pr.get("reviewers") or [] if v.get("id") == me), None)
        if mine and (mine.get("vote", 0) != 0 or mine.get("hasDeclined")):
            return None
        org = self.org_url or f"https://dev.azure.com/{ref['org']}"
        return {"host": "ado", "repo": f"{ref['project']}/{ref['repo']}", "number": ref["number"],
                "title": pr.get("title", ""),
                "url": f"{org}/{urllib.parse.quote(ref['project'])}/_git/{urllib.parse.quote(ref['repo'])}/pullrequest/{ref['number']}",
                "author": (pr.get("createdBy") or {}).get("displayName", ""), "created": pr.get("creationDate", ""),
                "draft": bool(pr.get("isDraft")), "required": bool(mine and mine.get("isRequired"))}

    def reply(self, client, ref, event: dict, text: str) -> dict:
        thread = event.get("thread")
        url = f"{self._base(ref)}/pullRequests/{ref['number']}/threads"
        if thread:
            r = client.post(f"{url}/{thread}/comments", headers=self.h, params={"api-version": self.API},
                            json={"content": text, "parentCommentId": event.get("raw_id") or 1, "commentType": 1})
        else:
            r = client.post(url, headers=self.h, params={"api-version": self.API},
                            json={"comments": [{"parentCommentId": 0, "content": text, "commentType": 1}],
                                  "status": "active"})
        if r.status_code >= 400:
            raise ReviewError(f"Azure DevOps refused the reply ({r.status_code}): {r.text[:300]}")
        return {"id": r.json().get("id"), "url": ""}


LIST_VERSION = 1  # of the kept PR lists' shape: a list kept in another shape is fetched again


def _list_sig(d: dict) -> str:
    """What a page would show differently: which PRs, and what each needs."""
    return json.dumps([[x.get("url"), x.get("marker"), x.get("draft"), x.get("required"), bool(x.get("tagged")),
                        x.get("title")] for x in d.get("prs", [])] + [d.get("problems", [])], default=str)


def is_bot(user: dict | None) -> bool:
    """A bot or app account (CI plans, cost reports, coverage): its comments are output, not discussion."""
    user = user or {}
    login = str(user.get("login") or user.get("displayName") or "")
    return user.get("type") == "Bot" or login.endswith("[bot]")


def bot_line(body: str) -> str:
    """One line standing in for a bot's comment: its first heading or line of text, and its size."""
    title = ""
    for line in (body or "").splitlines():
        t = re.sub(r"<[^>]+>|\[//\]: <>.*|[#*_`|]", " ", line)
        t = re.sub(r"\s+", " ", t).strip(" -:")
        if len(t) > 3:
            title = t[:100]
            break
    return f"(bot output: {title or 'no text'}; {len(body or '') // 1000 or 1} KB, not shown)"


def comment_text(body: str) -> str:
    body = body or ""
    return body if len(body) <= MAX_COMMENT_CHARS else body[:MAX_COMMENT_CHARS] + " … (cut)"


def pr_status(pr: dict, votes: list[dict], comments: list[dict], is_me, checks: dict | None, conflicts: bool,
              waiting_on: set[str] = frozenset()) -> dict:
    """What one of your open PRs needs from you. votes: [{who, state (approved, changes, rejected, waiting), at}];
    comments: [{who, at, body, url}] from people (bots left out); waiting_on: reviewers asked to look again.
    Adds votes (latest per reviewer), new (comments since your last one), needs ([{text, weight}]), marker (changes
    when something new needs you, so a new Focus item appears after you've marked the last one done)."""
    comments = sorted(comments, key=lambda c: c.get("at") or "")
    latest = {}
    for v in sorted(votes, key=lambda v: v.get("at") or ""):
        if v["who"] and not is_me(v["who"]):
            latest[v["who"]] = v
    mine = [c["at"] for c in comments if is_me(c["who"]) and c.get("at")]
    last_mine = max(mine) if mine else ""
    new = [c for c in comments if not is_me(c["who"]) and (c.get("at") or "") > last_mine]
    needs = []
    asked = [w for w, v in latest.items() if v["state"] in ("changes", "rejected", "waiting") and w not in waiting_on]
    if asked:
        needs.append({"text": f"{', '.join(asked[:2])} requested changes", "weight": 20})
    if new:
        who = list(dict.fromkeys(c["who"] for c in new))
        needs.append({"text": f"{len(new)} new comment{'s' if len(new) != 1 else ''} from {', '.join(who[:2])} since your "
                              f"last reply" if last_mine else f"{len(new)} comment{'s' if len(new) != 1 else ''} from "
                              f"{', '.join(who[:2])}", "weight": 15})
    if checks and checks.get("failed"):
        needs.append({"text": f"checks failing: {', '.join(checks['failed'][:2])}", "weight": 12})
    if conflicts:
        needs.append({"text": "merge conflicts", "weight": 10})
    approved = [w for w, v in latest.items() if v["state"] == "approved"]
    if approved and not asked and not conflicts and not (checks and checks.get("failed")) and not pr.get("draft"):
        needs.append({"text": f"approved by {', '.join(approved[:2])}: ready to merge", "weight": 8})
    marker = "|".join([",".join(sorted(asked)), new[-1]["at"] if new else "", ",".join((checks or {}).get("failed", [])),
                       str(conflicts), ",".join(sorted(approved))])
    activity = max([c.get("at") or "" for c in comments] + [v.get("at") or "" for v in votes] + [pr.get("created") or ""])
    return dict(pr, votes=[{"who": w, "state": v["state"]} for w, v in latest.items()], waiting_on=sorted(waiting_on),
                new=[{k: c.get(k) for k in ("who", "at", "url")} | {"body": (c.get("body") or "")[:600]} for c in new[-5:]],
                new_count=len(new), needs=needs, checks=checks, conflicts=conflicts, last_mine=last_mine,
                activity=activity, marker=marker)


def _general(c: dict) -> str:
    where = f"**{c['file']}{':' + str(c['line']) if c.get('line') else ''}** - " if c.get("file") else ""
    return where + c["comment"]


def _strip_html(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


# ---------------------------------------------------------------- prompts

PLAN_SYSTEM = ("You help a senior engineering leader review pull requests. Given a PR, list what to look up in their "
               "notes, meeting transcripts, chats, emails, design pages and other code repositories so the review "
               "reflects decisions already made. Return JSON only.")
REVIEW_SYSTEM = """You are reviewing a pull request on behalf of a senior engineering leader, using their review rules
and the context found in their notes, meeting transcripts, chats, emails, design pages and code.

Return JSON only, in this shape:
{"summary": "2-4 sentences: what the PR does and your overall view",
 "risk": "low" | "medium" | "high",
 "findings": [{"file": "path/in/repo or null", "line": <right-side line number from the diff, or null>,
               "severity": "blocker" | "major" | "minor" | "nit" | "question",
               "rule": <rule number or null>, "title": "short label",
               "comment": "the comment to post on the PR",
               "rationale": "private explanation for the reviewer, citing sources like [S3]",
               "evidence": "the exact line(s) from the diff that show the problem, copied verbatim",
               "impact": "what actually happens when it occurs, given the surrounding code",
               "already_raised_by": "name of whoever already raised this in the PR's discussion, or null",
               "sources": ["S3", ...]}],
 "overall_comment": "optional short comment for the PR as a whole, or empty"}

Rules for findings:
- Report real problems and important questions only; prefer a few high-value findings over many small ones. No praise.
- Check every applicable review rule. Cite the rule number when a finding comes from a rule.
- Use the context: when notes, transcripts or design pages record how something must work (a decision, a requirement,
  something a person said), check the PR against it and flag mismatches with the source in the rationale.
- "line" must be a numbered line shown in that file's diff (the number at the start of the line); otherwise null.
- Only claim what the code shown proves. The diff shows a few lines around each change, not whole files: never infer
  what a variable holds, what a function does, or the order things run in from names alone. If a finding depends on
  code you can't see (a definition, an earlier assignment, a caller), say so in the rationale and phrase the comment as
  a question rather than a claim.
- Rate severity by impact, not by the kind of problem. First work out what actually happens when it occurs: is
  there a fallback, retry or default; does an overall deadline or limit contain it; who would notice; can data be lost,
  corrupted or exposed. Write that in "impact". blocker: data loss or corruption, a security hole, an outage, or
  breaking a stated requirement. major: wrong behaviour users or operations will hit. minor: degraded, slower or
  costlier but safe (e.g. it falls back to the previous behaviour). nit: style and naming. question: you need the
  author's intent.
- Use the existing discussion on the PR. Don't raise a concern someone already raised that is still open: if you
  would, set "already_raised_by" to their name and say in the rationale what you'd add. Don't re-raise a thread that is
  fixed or closed unless the code shows the problem is still there. If a reply claims something ("handled elsewhere",
  "can't happen") that the code you can see contradicts, say so.
- The repository's conventions (its CLAUDE.md, AGENTS.md and similar files, when given) are rules too: flag changes
  that break them and name the file in the rationale.
- "evidence" must be copied verbatim from the diff. Every finding is checked against the full code afterwards, and
  findings the code contradicts are dropped.
- The "comment" is posted publicly on the PR under the reviewer's name. Make it self-contained and professional. Never
  quote or mention private notes, 1:1s, transcripts, chats or emails, or who said what in them; state the expectation
  as the reviewer's own position (e.g. "This flow should fail open when the risk service is down").
- The "rationale" is private: explain why, and cite sources by their [S#] labels. Don't invent sources."""


def _plan_prompt(pr: dict, repo: dict | None) -> str:
    files = "\n".join(f"- {f['path']} ({f['status']}, +{f.get('additions', '?')}/-{f.get('deletions', '?')})"
                      for f in pr["files"][:MAX_FILES])
    diff = "\n".join(f["patch"][:3000] for f in pr["files"][:15])[:20000]
    repo_bit = ""
    if repo:
        repo_bit = (f"Repository: {repo['label']} ({repo['full_name']}); project {repo['project']} {repo['version']}; "
                    f"{repo['description']}\n")
    return (f"{repo_bit}PR title: {pr['title']}\nPR description:\n{pr['description'][:4000]}\n\n"
            + (f"Linked work items:\n" + "\n".join(pr["work_items"])[:4000] + "\n\n" if pr["work_items"] else "")
            + f"Changed files:\n{files}\n\nDiff excerpt:\n{diff}\n\n"
            'Return JSON: {"note_queries": [up to 6 short search queries for decisions, requirements, designs and '
            'discussions about this change, e.g. a process name, feature or system name], "people": [people likely '
            'involved, if named], "code_queries": [up to 4 exact identifiers (class, function, table or config names) '
            'worth looking up in other repositories]}')


def _diff_text(pr: dict) -> tuple[str, dict[str, set[int]]]:
    parts, valid, used = [], {}, 0
    for f in pr["files"]:
        numbered, lines = number_patch(f["patch"] or "")
        valid[f["path"]] = lines
        if not numbered:
            parts.append(f"### {f['path']} ({f['status']}, no text diff)")
            continue
        if len(numbered) > MAX_FILE_DIFF_CHARS:
            numbered = numbered[:MAX_FILE_DIFF_CHARS] + "\n… (diff truncated)"
        if used + len(numbered) > MAX_DIFF_CHARS:
            parts.append(f"### {f['path']} (diff omitted: the PR is large)")
            continue
        used += len(numbered)
        parts.append(f"### {f['path']} ({f['status']})\n{numbered}")
    return "\n\n".join(parts), valid


def _discussion_text(discussion: list[str], limit: int = MAX_DISCUSSION_CHARS) -> str:
    """The PR's discussion, oldest first; when it's long, the newest comments are kept."""
    kept, used, per = [], 0, max(400, limit // 3)  # no one comment takes more than a third of the room
    for line in reversed(discussion):
        if len(line) > per:
            line = line[:per] + " … (cut)"
        if used + len(line) > limit:
            break
        kept.append(line)
        used += len(line)
    left_out = len(discussion) - len(kept)
    return (f"({left_out} earlier comment(s) not shown)\n" if left_out else "") + "\n".join(reversed(kept))


def _conventions_text(conventions: list[dict]) -> str:
    return "\n\n".join(f"### {c['path']}\n{c['text']}" for c in conventions)


def _rule_references(rules: list[dict]) -> str:
    """The documents rules carry (imported skills' references), within the prompt's budget."""
    parts, used = [], 0
    for i, r in enumerate(rules):
        ref = (r.get("reference") or "").strip()
        if not ref:
            continue
        if used + len(ref) > MAX_REFERENCES_IN_PROMPT:
            parts.append(f"(the reference of rule {i + 1}, {r['name']}, is left out: too long for one review)")
            continue
        used += len(ref)
        parts.append(f"--- Reference for rule {i + 1} ({r['name']}) ---\n{ref}")
    if not parts:
        return ""
    return ("Rule references (documents the rules cite; findings under a rule should name the clause or section they "
            "break). Some were written as instructions for an interactive assistant: apply their checks, severities "
            "and scope, but answer only in the JSON format asked for, and don't fetch anything they mention.\n\n"
            + "\n\n".join(parts) + "\n\n")


def _review_prompt(pr, repo, rules, context, focus, diff, conventions=None) -> str:
    rules_text = "\n".join(f"{i + 1}. {r['name']}: {r['text']}" for i, r in enumerate(rules)) or "(no rules set)"
    ctx = "\n\n".join(f"[{c['label']}] {c['kind']} | {c['title']} | {c.get('date', '')}"
                      f"{' | people: ' + ', '.join(c['people']) if c.get('people') else ''}\n{c['text']}"
                      for c in context) or "(nothing relevant found)"
    repo_bit = ""
    if repo:
        repo_bit = (f"Repository: {repo['label']} ({repo['full_name']}), project {repo['project']} {repo['version']}, "
                    f"status {repo['status']}. {repo['description']}\n")
    return (f"{repo_bit}PR: {pr['title']} by {pr['author']} ({pr['source_branch']} -> {pr['target_branch']})\n"
            f"Description:\n{pr['description'][:6000]}\n\n"
            + (f"Linked work items:\n" + "\n\n".join(pr["work_items"])[:8000] + "\n\n" if pr["work_items"] else "")
            + (f"Existing discussion on the PR (oldest first):\n{_discussion_text(pr['discussion'])}\n\n"
               if pr["discussion"] else "")
            + f"Review rules:\n{rules_text}\n\n"
            + _rule_references(rules)
            + (f"Repository conventions (the repo's own instructions; treat them as rules):\n"
               f"{_conventions_text(conventions)}\n\n" if conventions else "")
            + (f"The reviewer's instructions for this review: {focus}\n\n" if focus else "")
            + f"Context from the reviewer's sources (private):\n{ctx}\n\nDiff (right-side line numbers on the left):\n{diff}")


def _json(text: str) -> dict:
    """The model's JSON answer. When a reply holds several objects (a model sometimes corrects itself and writes a
    second answer), the last complete one is its final answer."""
    decoder, found, i = json.JSONDecoder(), [], 0
    while True:
        i = text.find("{", i)
        if i < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        if isinstance(obj, dict):
            found.append(obj)
        i = end
    if not found:
        raise ReviewError("the model did not return valid JSON; try again")
    return found[-1]


# ---------------------------------------------------------------- the store and the job

class Reviews:
    def __init__(self, db, repositories, settings_fn, connectors_fn, search_url: str, search_token: str,
                 enricher_url: str, admin_token: str, user: int = OWNER):
        self.db, self.repositories, self.user = db, repositories, user  # the repository list (hub/repositories.py)
        self.settings_fn, self.connectors_fn = settings_fn, connectors_fn
        self.search_url, self.search_token = search_url.rstrip("/"), search_token
        self.enricher_url, self.admin_token = enricher_url.rstrip("/"), admin_token
        self.data, self.items = db.repo("reviews"), db.repo("items")  # reviews, rules, events, threads
        self.wake = threading.Event()
        self._lists: dict[str, dict] = {}  # "requests", "mine": the last lists from GitHub and Azure DevOps
        self._lists_running: set[str] = set()
        self._lists_lock = threading.Lock()
        self._prepared_cache: dict[str, dict] = {}  # "<host>:<repo key>#<number>" -> {at, pr, repo, summary}

    # ---- before a review: the PR, what will apply, and which model

    def model_choices(self) -> list[dict]:
        """The models a review can run on: the review model, and the coding model when one is set."""
        s = self.settings_fn()
        out = [{"key": "review", "label": "Review model", "endpoint": s.get("review_endpoint", "cloud"),
                "model": s.get("review_model", ""), "default": True}]
        if s.get("coding_model"):
            out.append({"key": "coding", "label": "Coding model",
                        "endpoint": s.get("coding_endpoint") or s.get("review_endpoint", "cloud"),
                        "model": s["coding_model"], "default": False})
        return out

    def _choice(self, key: str | None) -> dict:
        choices = {c["key"]: c for c in self.model_choices()}
        key = key or "review"
        if key not in choices:
            raise ReviewError("no coding model is set (Settings > AI models)" if key == "coding"
                              else "model must be review or coding")
        return choices[key]

    def _prepared(self, pr_url: str) -> tuple[dict, dict, dict | None, object]:
        """(ref, pr, repo, host) for a PR, fetched at most once per PREPARED_SECONDS."""
        ref = parse_pr(pr_url)
        key = f"{ref['host']}:{ref['key']}#{ref['number']}"
        cache = self._prepared_cache
        hit = cache.get(key)
        host = self._host(ref)
        if hit and time.time() - hit["at"] < PREPARED_SECONDS:
            return ref, hit["pr"], hit["repo"], host
        with httpx.Client(timeout=60, trust_env=False) as client:
            pr = host.fetch(client, ref)
            pr["conventions"] = self._conventions(client, host, ref, pr)
        repo = self.repositories.find(ref["key"], self.user) if self.repositories else None
        for k in [k for k, v in cache.items() if time.time() - v["at"] >= PREPARED_SECONDS]:
            del cache[k]
        cache[key] = {"at": time.time(), "pr": pr, "repo": repo, "summary": None}
        return ref, pr, repo, host

    def prepare(self, pr_url: str) -> dict:
        """What the start page shows for a PR before anything runs: its facts, the rules and repository instructions
        that will apply, the context sources, the models to choose from, and an earlier review of it, if any."""
        ref, pr, repo, _h = self._prepared(pr_url)
        files = pr.get("files") or []
        rules = self.rules_for(repo)
        same = lambda r: bool(r) and (r["host"], r["key"], r["number"]) == (ref["host"], ref["key"], ref["number"])
        earlier = [rid for rid, url in self.data.urls(self.user) if same(_try_parse(url))]
        return {
            "pr_url": pr_url.strip(),
            "pr": {"title": pr.get("title", ""), "description": (pr.get("description") or "")[:6000],
                   "author": pr.get("author", ""), "url": pr.get("url", ""), "state": pr.get("state", ""),
                   "source_branch": pr.get("source_branch", ""), "target_branch": pr.get("target_branch", ""),
                   "repo_label": repo["label"] if repo else ref["key"], "host": ref["host"],
                   "additions": sum(f.get("additions", 0) or 0 for f in files),
                   "deletions": sum(f.get("deletions", 0) or 0 for f in files),
                   "files": [{"path": f["path"], "status": f.get("status", ""), "additions": f.get("additions", 0),
                              "deletions": f.get("deletions", 0)} for f in files[:200]],
                   "file_count": len(files), "comments": len(pr.get("comments") or []),
                   "work_items": pr.get("work_items") or []},
            "rules": [{"n": i + 1, "id": r["id"], "name": r["name"], "scope": r["scope"],
                       "text": (r.get("text") or "")[:600]} for i, r in enumerate(rules)],
            "conventions": [c["path"] for c in pr.get("conventions") or []],
            "sources": self.sources_for(None),
            "models": self.model_choices(),
            "planner_model": self.settings_fn().get("planner_model", ""),
            "earlier_review": earlier[-1] if earlier else None,
            "too_big": len(files) > MAX_FILES,
            "max_files": MAX_FILES,
        }

    def summarize(self, pr_url: str) -> dict:
        """A short, neutral summary of the PR from the quick model (cached with the prepared PR)."""
        ref, pr, repo, _h = self._prepared(pr_url)
        entry = self._prepared_cache[f"{ref['host']}:{ref['key']}#{ref['number']}"]
        if entry.get("summary"):
            return entry["summary"]
        diff, _valid = _diff_text(pr)
        files = "\n".join(f"{f.get('status', '')} {f['path']} (+{f.get('additions', 0)} -{f.get('deletions', 0)})"
                          for f in (pr.get("files") or [])[:MAX_FILES])
        prompt = (f"Title: {pr.get('title', '')}\nAuthor: {pr.get('author', '')}\n"
                  f"Branches: {pr.get('source_branch', '')} -> {pr.get('target_branch', '')}\n"
                  f"Description:\n{(pr.get('description') or '(none)')[:6000]}\n\nChanged files:\n{files}\n\n"
                  f"Diff (may be cut):\n{diff[:40_000]}")
        model = self.settings_fn().get("planner_model", "")
        with httpx.Client(timeout=60, trust_env=False) as client:
            out = _json(self._llm(client, prompt, SUMMARY_SYSTEM, model, 800, "review_summary"))
        summary = {"summary": str(out.get("summary") or "").strip(),
                   "areas": [str(a).strip() for a in (out.get("areas") or []) if str(a).strip()][:4],
                   "model": model}
        entry["summary"] = summary
        return summary

    def _model_of(self, review_id: str) -> tuple[str, str]:
        """(endpoint, model) a review runs on: the one chosen when it started, else today's review model."""
        s = self.settings_fn()
        r = self.data.get(self.user, review_id) or {}
        m = r.get("models") or {}
        return (m.get("endpoint") or s.get("review_endpoint", "cloud"), m.get("review") or s.get("review_model", ""))

    # ---- rules

    def rules(self) -> list[dict]:
        return self.data.rules(self.user)

    def rules_public(self) -> list[dict]:
        """The rules for the page: a reference's size and file names instead of its text."""
        return [{k: v for k, v in r.items() if k != "reference"}
                | {"reference_chars": len(r["reference"]), "reference_files": re.findall(r"^===== (.+?) =====$", r["reference"], re.M)}
                for r in self.rules()]

    def import_skill(self, filename: str, data: bytes, scope: str = "all") -> dict:
        """A rule from a skill (SKILL.md with optional references/*.md, as a .zip, or a single .md): its instructions
        become the rule, its other files the rule's reference. Importing a skill with the same name again replaces it
        (keeping whether it's on and, unless a scope is given, its scope). Nothing in it is run."""
        import io
        import zipfile
        if len(data) > MAX_SKILL_BYTES:
            raise ReviewError("the skill is too large (2 MB at most)")
        files: dict[str, str] = {}
        if filename.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    total = 0
                    for info in z.infolist():
                        if info.is_dir() or not info.filename.lower().endswith(".md"):
                            continue
                        total += info.file_size
                        if total > MAX_SKILL_BYTES:
                            raise ReviewError("the skill's text is too large")
                        files[info.filename.replace("\\", "/")] = z.read(info).decode("utf-8", "replace")
            except zipfile.BadZipFile:
                raise ReviewError("not a zip file")
        elif filename.lower().endswith(".md"):
            files[filename] = data.decode("utf-8", "replace")
        else:
            raise ReviewError("import a skill as a .zip or a .md file")
        skills = sorted((k for k in files if k.rsplit("/", 1)[-1].lower() == "skill.md"), key=lambda k: k.count("/"))
        main = skills[0] if skills else (next(iter(files)) if len(files) == 1 else None)
        if not main:
            raise ReviewError("no SKILL.md in the zip")
        text = files.pop(main)
        meta = {}
        m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
        if m:
            for line in m.group(1).splitlines():
                k, _, v = line.partition(":")
                if v.strip():
                    meta[k.strip().lower()] = v.strip().strip("\"'")
            text = text[m.end():]
        name = (meta.get("name") or main.rsplit("/", 1)[-1].rsplit(".", 1)[0]).strip()[:200]
        body = text.strip()
        rule_text = (meta.get("description", "") + "\n\n" + body).strip()
        refs = [(k, files[k]) for k in sorted(files)]
        if len(rule_text) > MAX_RULE_CHARS:  # long instructions: the rule points at them, and they lead the reference
            refs.insert(0, (main, body))
            rule_text = (meta.get("description", "") + "\n\nApply the instructions in this rule's reference ("
                         + main.rsplit("/", 1)[-1] + ") and the documents after it.").strip()
        reference = "\n\n".join(f"===== {k} =====\n{v.strip()}" for k, v in refs)
        if len(reference) > MAX_REFERENCE_CHARS:
            raise ReviewError(f"the skill's reference files are too long ({len(reference) // 1000} KB; "
                              f"{MAX_REFERENCE_CHARS // 1000} KB at most)")
        old = next((r for r in self.rules() if r["name"].lower() == name.lower()), None)
        saved = self.save_rule(old["id"] if old else None, {
            "name": name, "text": rule_text, "reference": reference,
            "scope": scope or (old["scope"] if old else "all"), "enabled": old["enabled"] if old else True,
            "source": f"skill:{filename.rsplit('/', 1)[-1][:120]} {time.strftime('%Y-%m-%d')}"})
        return next(r for r in self.rules_public() if r["id"] == saved["id"]) | {"replaced": bool(old)}

    def save_rule(self, rule_id: str | None, body: dict) -> dict:
        name, text, scope = body.get("name"), body.get("text"), body.get("scope", "all")
        if not isinstance(name, str) or not name.strip() or not isinstance(text, str) or not text.strip():
            raise ReviewError("a rule needs a name and text")
        if not isinstance(scope, str) or not re.fullmatch(r"all|project:.{1,120}|repo:(github|ado):\S{3,300}", scope):
            raise ReviewError("scope must be all, project:<name> or repo:<repository key>")
        enabled = body.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ReviewError("enabled must be true or false")
        reference, source = body.get("reference"), body.get("source")
        if reference is not None and (not isinstance(reference, str) or len(reference) > MAX_REFERENCE_CHARS):
            raise ReviewError(f"a rule's reference is text of at most {MAX_REFERENCE_CHARS // 1000} KB")
        if rule_id and not self.data.rule_exists(self.user, rule_id):
            raise ReviewError("no such rule")
        rule_id = rule_id or uuid.uuid4().hex[:12]
        self.data.save_rule(self.user, {"id": rule_id, "name": name.strip()[:200], "text": text.strip()[:MAX_RULE_CHARS],
                                        "scope": scope, "enabled": enabled, "created": time.time()},
                            reference, str(source or "")[:200])
        return next(r for r in self.rules() if r["id"] == rule_id)

    def delete_rule(self, rule_id: str) -> None:
        self.data.delete_rule(self.user, rule_id)

    def rules_for(self, repo: dict | None) -> list[dict]:
        out = []
        for r in self.rules():
            if not r["enabled"]:
                continue
            s = r["scope"]
            if s == "all" or (repo and (s == f"repo:{repo['key']}" or
                                        (repo["project"] and s.lower() == f"project:{repo['project']}".lower()))):
                out.append(r)
        return out

    # ---- reviews

    def snapshot(self, review_id: str) -> dict:
        """The review with its PR (files, diffs, discussion, head commit) and a reader for files at the PR's latest
        commit. Fetched once and kept for 10 minutes, for questions about the review."""
        cache = self.__dict__.setdefault("_snapshots", {})
        hit = cache.get(review_id)
        if hit and time.time() - hit["at"] < 600:
            return hit
        review = self.get(review_id)
        ref = parse_pr(review["pr_url"])
        with httpx.Client(timeout=60, trust_env=False) as client:
            pr = self._host(ref).fetch(client, ref)
        hit = {"at": time.time(), "review": review, "ref": ref, "pr": pr, "texts": {}}
        cache[review_id] = hit
        return hit

    def pr_file_text(self, snap: dict, path: str) -> str:
        if path not in snap["texts"]:
            with httpx.Client(timeout=60, trust_env=False) as client:
                snap["texts"][path] = self._host(snap["ref"]).file_text(client, snap["ref"], path,
                                                                        snap["pr"].get("head_commit") or "") or ""
        return snap["texts"][path]

    @staticmethod
    def pr_file_url(snap: dict, path: str, start: int | None = None, end: int | None = None) -> str:
        ref, head = snap["ref"], snap["pr"].get("head_commit") or ""
        if ref["host"] == "github":
            return (f"https://github.com/{ref['owner']}/{ref['repo']}/blob/{head}/{urllib.parse.quote(path)}"
                    + (f"#L{start}-L{end}" if start else ""))
        base = snap["pr"].get("url", "").split("/pullrequest/")[0]
        return (f"{base}?path=/{urllib.parse.quote(path)}&version=GC{head}"
                + (f"&line={start}&lineEnd={end}&lineStartColumn=1&lineEndColumn=1&lineStyle=plain" if start else ""))

    def delete(self, review_id: str) -> None:
        """Remove a review with its events and threads (nothing on the PR changes)."""
        review = self.get(review_id)
        if review["status"] == "running":
            raise ReviewError("the review is still running; wait for it to finish")
        self.data.delete(review_id)

    # ---- lists from GitHub and Azure DevOps: kept, so a page shows them at once

    def _kept_list(self, name: str, fetch, refresh: bool, max_age: float) -> dict:
        """The kept list, at once; when it's older than max_age a fresh one is fetched in the background, and the
        person's open pages hear about it if anything changed ("refreshing" says one is on its way). Only the first
        time, or with refresh, does the caller wait for GitHub and Azure DevOps."""
        with self._lists_lock:
            kept = self._lists.get(name)
            if kept is None:  # after a restart: the lists kept in the database
                saved = self.data.kept_list(self.user, name)
                if saved and saved.get("v") == LIST_VERSION:
                    kept = self._lists[name] = saved
        if kept is None or refresh:
            return self._fetch_list(name, fetch)
        if time.time() - kept["at"] >= max_age:
            self._refresh_list(name, fetch)
        with self._lists_lock:
            return dict(kept, refreshing=name in self._lists_running)

    def _fetch_list(self, name: str, fetch) -> dict:
        data = dict(fetch(), v=LIST_VERSION)
        with self._lists_lock:
            self._lists[name] = data
        self.data.keep_list(self.user, name, data)
        return dict(data, refreshing=False)

    def _refresh_list(self, name: str, fetch) -> None:
        with self._lists_lock:
            if name in self._lists_running:
                return  # one at a time
            self._lists_running.add(name)
            before = self._lists.get(name)

        def run():
            try:
                after = self._fetch_list(name, fetch)
                if before is None or _list_sig(before) != _list_sig(after):
                    self.on_change("reviews")
            except Exception:
                log.exception("refreshing the %s list failed", name)
            finally:
                with self._lists_lock:
                    self._lists_running.discard(name)
        threading.Thread(target=run, name=f"pr-list-{name}-{self.user}", daemon=True).start()

    def my_prs(self, refresh: bool = False, max_age: float = 120) -> dict:
        """Your open PRs from every GitHub and Azure DevOps connector, with what each needs from you (kept: see
        _kept_list)."""
        return self._kept_list("mine", self._fetch_my_prs, refresh, max_age)

    def _fetch_my_prs(self) -> dict:
        prs, problems = [], []
        with httpx.Client(timeout=60, trust_env=False) as client:
            for c in self.connectors_fn():
                if c["type"] not in ("github", "azure_devops"):
                    continue
                try:
                    if c["type"] == "github":
                        found = GitHub(c["settings"], c["secrets"]).my_prs(client, c["settings"].get("orgs") or [])
                    else:
                        found = AzureDevOps(c["settings"], c["secrets"]).my_prs(client)
                except (ReviewError, httpx.HTTPError) as e:
                    problems.append(f"{c['name']}: {e}"[:300])
                    continue
                prs += [dict(x, connector=c["name"]) for x in found]
        prs.sort(key=lambda x: x["activity"] or "", reverse=True)  # newest activity first, then what needs you most
        prs.sort(key=lambda x: (not x["needs"], -sum(n["weight"] for n in x["needs"])))
        return {"prs": prs, "problems": problems, "at": time.time()}

    def review_requests(self, refresh: bool = False) -> dict:
        """Open PRs waiting on your review, from every GitHub and Azure DevOps connector (kept: see _kept_list), less
        the ones you marked Reviewed (listed apart, with an undo)."""
        got = self._kept_list("requests", self._fetch_requests, refresh, 60)
        return self._split_requests(got, [dict(x) for x in got["prs"]])

    def _fetch_requests(self) -> dict:
        prs, problems = [], []
        tagged = self._chat_tags()
        with httpx.Client(timeout=60, trust_env=False) as client:
            for c in self.connectors_fn():
                if c["type"] not in ("github", "azure_devops"):
                    continue
                try:
                    if c["type"] == "github":
                        found = GitHub(c["settings"], c["secrets"]).review_requests(client, c["settings"].get("orgs") or [])
                    else:
                        found = AzureDevOps(c["settings"], c["secrets"]).review_requests(client)
                except (ReviewError, httpx.HTTPError) as e:
                    problems.append(f"{c['name']}: {e}"[:300])
                    continue
                prs += [dict(x, connector=c["name"], reason="reviewer") for x in found]
            # PRs you were tagged on in a chat: still open, not yours, not reviewed or voted on yet
            have = {x["url"].rstrip("/").lower(): x for x in prs}
            for url, tag in tagged.items():
                hit = have.get(url)
                if hit:
                    hit["tagged"] = tag
                    continue
                try:
                    ref = parse_pr(url)
                    pr = self._host(ref).open_for_me(client, ref)
                except (ReviewError, httpx.HTTPError, ValueError, KeyError) as e:
                    log.info("tagged PR %s: %s", url, e)
                    continue
                if pr:
                    prs.append(dict(pr, connector="", reason="tagged", tagged=tag))
        return {"prs": prs, "problems": problems, "at": time.time()}

    def _split_requests(self, got: dict, prs: list[dict]) -> dict:
        reviewed, marked = {}, {}
        for r in reversed(self.data.recent(self.user, 5000)):  # oldest first: the latest review of a PR wins
            key = r["pr_url"].rstrip("/").lower()
            if r["status"] == "reviewed":
                marked[key] = r
            else:
                reviewed[key] = r["id"]
        waiting, done = [], []
        for x in prs:
            key = x["url"].rstrip("/").lower()
            x["review_id"] = reviewed.get(key, "")
            if key in marked:  # you said you reviewed it elsewhere: out of the list, with an undo
                done.append(dict(x, marked_id=marked[key]["id"], marked_at=marked[key]["created"]))
            else:
                waiting.append(x)
        waiting.sort(key=lambda x: x["created"] or "")
        done.sort(key=lambda x: x["marked_at"], reverse=True)
        return dict(got, prs=waiting, marked=done)

    def mark_reviewed(self, pr_url: str, title: str = "", author: str = "", repo: str = "",
                      outcome: dict | None = None) -> dict:
        """A PR you reviewed outside Priority Hub (on GitHub, in Azure DevOps or with another tool). It's kept with your
        past reviews and leaves "Waiting on your review". Nothing is sent to the PR.

        outcome, when the review was recorded by a tool (Claude through the MCP server): who reviewed it, the verdict,
        a summary, the risk, findings and notes (see clean_outcome). Recording again replaces the earlier outcome."""
        ref = parse_pr(pr_url)
        url = pr_url.strip()
        res = clean_outcome(outcome) if outcome is not None else None
        fields = {"result": res, "step": outcome_label(res)} if res else {}
        for r in self.data.recent(self.user, 5000):
            if r["status"] == "reviewed" and r["pr_url"].rstrip("/").lower() == url.rstrip("/").lower():
                if fields:  # marked already: keep the record, with the newer outcome
                    self.data.update(self.user, r["id"], {**fields, "finished": time.time()})
                    self.on_change("reviews")
                return self.get(r["id"])
        review_id, now = uuid.uuid4().hex[:12], time.time()
        self.data.add(self.user, {"id": review_id, "pr_url": url, "host": ref["host"], "repo_key": ref["key"],
                                  "title": (title or "")[:300], "status": "reviewed", "created": now, "finished": now,
                                  "pr": json.dumps({"url": url, "author": (author or "")[:200],
                                                    "repo_label": (repo or "")[:200]}),
                                  **({"result": json.dumps(res), "step": fields["step"]} if res else {})})
        self.on_change("reviews")
        return self.get(review_id)

    def _my_names(self) -> list[str]:
        import os
        names = [n for n in self.settings_fn().get("my_names") or [] if n.strip()]
        names = names or [n for n in os.environ.get("OWNER_NAMES", "").split(",") if n.strip()]
        return sorted({n.strip().lower() for n in names}, key=len, reverse=True)

    def _chat_tags(self) -> dict[str, dict]:
        """PR links in Teams chats from the last TAG_DAYS days, in a message from someone else that names you (or in
        that sender's message just before it). url (lowercased) -> {by, chat, when}."""
        names = self._my_names()
        if not names:
            return {}
        named = re.compile(r"(?<![\w])(" + "|".join(re.escape(n) for n in names) + r")(?![\w])", re.I)
        rows = self.items.of_kind_since(self.user, "chat", time.time() - TAG_DAYS * 86400, with_body=True)
        found = {}
        for title, body in ((r["title"], r["body"]) for r in rows):
            msgs = []
            for line in (body or "").splitlines():
                m = CHAT_MSG.match(line)
                if m:
                    msgs.append([m.group(1), m.group(2).strip(), m.group(3)])
                elif msgs:
                    msgs[-1][2] += " " + line
            for i, (when, who, text) in enumerate(msgs):
                if named.search(who) or not named.search(text):
                    continue  # your own message, or one that doesn't name you
                links = PR_LINK.findall(text)
                if not links and i and msgs[i - 1][1] == who:
                    links = PR_LINK.findall(msgs[i - 1][2])  # "please review" right after the link
                for url in links:
                    found.setdefault(url.rstrip("/").lower(), {"by": who, "chat": title, "when": when})
        return found

    def list(self, limit: int = 50) -> list[dict]:
        return self.data.recent(self.user, limit)

    def unread(self) -> dict:
        rows = self.data.unread(self.user, 20)
        return {"count": len(rows), "latest": rows}

    def events(self, review_id: str) -> list[dict]:
        return self.data.events(review_id)

    def mark_seen(self, review_id: str) -> None:
        self._own(review_id)
        self.data.mark_seen(review_id)

    def _own(self, review_id: str) -> None:
        """Every call with a review id starts here or in get(): someone else's review is "no such review"."""
        if not self.data.exists(self.user, review_id):
            raise ReviewError("no such review")

    def get(self, review_id: str) -> dict:
        d = self.data.get(self.user, review_id)
        if not d:
            raise ReviewError("no such review")
        d.pop("context_text", None)
        d["events"] = self.events(review_id)
        d["threads"] = self.threads(review_id)
        return d

    def _context_text(self, review_id: str) -> list[dict]:
        r = self.data.get(self.user, review_id)
        return r["context_text"] if r else []

    def _update(self, review_id: str, **fields) -> None:
        self.data.update(self.user, review_id, fields)
        if fields.keys() & {"status", "step", "result", "posted"}:  # not the watcher's last_checked
            self.on_change("reviews")

    def on_change(self, topic: str) -> None:
        """Told when this person's reviews change (the hub sends it to their open pages)."""

    def sources_for(self, chosen: dict | None) -> dict:
        """This review's source groups: the defaults, with any the reviewer changed for it."""
        out = dict(self.settings_fn().get("review_sources") or {})
        for k, v in (chosen or {}).items():
            if k not in ("notes", "messages", "work", "code") or not isinstance(v, bool):
                raise ReviewError("sources must map notes, messages, work and code to true or false")
            out[k] = v
        return {k: bool(out.get(k, True)) for k in ("notes", "messages", "work", "code")}

    def start(self, pr_url: str, focus: str = "", sources: dict | None = None, model: str | None = None) -> dict:
        ref = parse_pr(pr_url)
        sources = self.sources_for(sources)
        choice = self._choice(model)
        review_id = uuid.uuid4().hex[:12]
        self.data.add(self.user, {"id": review_id, "pr_url": pr_url.strip(), "host": ref["host"], "repo_key": ref["key"],
                                  "status": "running", "step": "starting", "focus": (focus or "")[:2000],
                                  "created": time.time()})
        self._update(review_id, models={"choice": choice["key"], "review": choice["model"],
                                        "endpoint": choice["endpoint"]})
        threading.Thread(target=self._run, args=(review_id, ref, focus or "", sources), name=f"review-{review_id}",
                         daemon=True).start()
        return self.get(review_id)

    def _host(self, ref):
        ctype = "github" if ref["host"] == "github" else "azure_devops"
        candidates = [c for c in self.connectors_fn() if c["type"] == ctype]
        if ref["host"] == "ado":
            org_match = [c for c in candidates
                         if c["settings"].get("org_url", "").rstrip("/").lower().endswith("/" + ref["org"].lower())]
            candidates = org_match or candidates
        if not candidates:
            raise ReviewError(f"add a {ctype} connector with a token first (Admin > Sources and connectors)")
        c = candidates[0]
        return (GitHub if ctype == "github" else AzureDevOps)(c["settings"], c["secrets"])

    def _llm(self, client, prompt: str, system: str, model: str, max_tokens: int, purpose: str,
             endpoint: str | None = None) -> str:
        s = self.settings_fn()
        for attempt in range(4):
            r = client.post(f"{self.enricher_url}/llm/generate", headers=users.headers(self.user, self.admin_token),
                            json={"endpoint": endpoint or s.get("review_endpoint", "cloud"), "model": model, "prompt": prompt,
                                  "system": system, "max_tokens": max_tokens, "purpose": purpose, "json": True},
                            timeout=360)
            if r.status_code < 400:
                return r.json()["text"]
            error = r.json().get("error", r.text) if r.headers.get("content-type", "").startswith("application/json")                 else r.text
            # the provider is briefly busy (HTTP 429/503): wait and try again; anything else (e.g. a spending limit) stops
            if attempt < 3 and any(code in error for code in ("HTTP 429", "HTTP 503", "HTTP 500", "ReadTimeout")):
                time.sleep(5 * (attempt + 1))
                continue
            raise ReviewError(f"the AI model is not available: {error[:300]}")

    def _search(self, client, path: str, **params) -> dict:
        headers = users.headers(self.user, self.search_token) if self.search_token else {}
        r = client.get(f"{self.search_url}/api/v1/{path}", params=params, headers=headers, timeout=60)
        if r.status_code >= 400:
            return {}
        return r.json()

    def _run(self, review_id: str, ref: dict, focus: str, sources: dict | None = None) -> None:
        sources = sources or self.sources_for(None)
        s = self.settings_fn()
        endpoint, review_model = self._model_of(review_id)
        try:
            with httpx.Client(timeout=60, trust_env=False) as client:
                host = self._host(ref)
                self._update(review_id, step="reading the pull request")
                pr = host.fetch(client, ref)
                repo = self.repositories.find(ref["key"], self.user) if self.repositories else None
                pr_view = {k: pr[k] for k in ("title", "description", "author", "url", "source_branch",
                                              "target_branch", "state", "work_items")}
                pr_view["files"] = [{"path": f["path"], "status": f["status"]} for f in pr["files"]]
                pr_view["repo_label"] = repo["label"] if repo else ref["key"]
                self._update(review_id, title=pr["title"][:300], pr=pr_view, step="planning what to look up")

                if any(sources.values()):
                    plan = _json(self._llm(client, _plan_prompt(pr, repo), PLAN_SYSTEM, s.get("planner_model", ""),
                                           1500, "review_planning"))
                else:
                    plan = {}  # nothing to search: skip planning too
                self._update(review_id, step="searching notes, sources and code")
                context = self._gather(client, pr, repo, plan, sources)
                self._update(review_id, context=[{k: c[k] for k in c if k != "text"} for c in context],
                             context_text=context, step="reviewing",
                             models={"planner": s.get("planner_model", ""), "review": review_model,
                                     "endpoint": endpoint, "choice": (self.data.get(self.user, review_id) or {}).get(
                                         "models", {}).get("choice", "review"),
                                     "prompt_version": PROMPT_VERSION, "sources": sources})

                rules = self.rules_for(repo)
                self._update(review_id, step="reading the repository's conventions")
                conventions = self._conventions(client, host, ref, pr)
                self._update(review_id, step="reviewing")
                diff, valid = _diff_text(pr)
                result = _json(self._llm(client, _review_prompt(pr, repo, rules, context, focus, diff, conventions),
                                         REVIEW_SYSTEM, review_model, 8000, "reviews", endpoint))
                result = self._clean(result, valid, rules, context)
                result["conventions"] = [c["path"] for c in conventions]
                pr["conventions"] = conventions
                result["rules"] = [{"n": i + 1, "id": r["id"], "name": r["name"]} for i, r in enumerate(rules)]
                result["plan"] = plan
                result = self._verify(client, host, ref, pr, result, review_id)
                self._update(review_id, result=result, status="done", step="done", finished=time.time())
        except Exception as e:
            if not isinstance(e, ReviewError):
                log.error("review %s failed:\n%s", review_id, traceback.format_exc())
            self._update(review_id, status="failed", error=str(e)[:1000], finished=time.time())

    def _conventions(self, client, host, ref: dict, pr: dict) -> list[dict]:
        """The repository's own instructions at the PR's latest commit: CLAUDE.md, AGENTS.md and the like at the root,
        and CLAUDE.md / AGENTS.md in the folders of the changed files (closest folders last, as they are more
        specific)."""
        head = pr.get("head_commit") or ""
        if not head:
            return []
        folders = []
        for f in pr.get("files", []):
            parts = f["path"].split("/")[:-1]
            for i in range(1, len(parts) + 1):
                d = "/".join(parts[:i])
                if d not in folders:
                    folders.append(d)
        folders.sort(key=lambda d: (d.count("/"), d))
        paths = list(ROOT_CONVENTION_FILES) + [f"{d}/{n}" for d in folders[:12] for n in CONVENTION_FILES]
        out, used = [], 0
        for path in paths[:30]:
            try:
                text = (host.file_text(client, ref, path, head) or "").strip()
            except (ReviewError, httpx.HTTPError):
                continue
            if not text or text.lstrip().startswith(("{", "<")) and "message" in text[:200].lower():
                continue  # missing (some hosts answer with an error document)
            text = text[:8000]
            if used + len(text) > MAX_CONVENTIONS_CHARS:
                break
            used += len(text)
            out.append({"path": path, "text": text})
        return out

    # ---- checking findings against the code

    def _verify(self, client, host, ref: dict, pr: dict, result: dict, review_id: str) -> dict:
        """Check each finding against the code at the PR's latest commit. Refuted ones move to result["dropped"]
        (kept for the record, and restorable); the rest carry the check's verdict."""
        head = pr.get("head_commit") or ""
        texts: dict[str, list[str] | None] = {}

        def lines_of(path):
            if path not in texts:
                try:
                    texts[path] = (host.file_text(client, ref, path, head) or "").splitlines() if head else []
                except (ReviewError, httpx.HTTPError):
                    texts[path] = []
            return texts[path]

        endpoint, model = self._model_of(review_id)
        changed = [f["path"] for f in pr.get("files", []) if f.get("status") not in ("removed", "deleted", "delete")]
        kept, dropped = [], list(result.get("dropped") or [])
        todo = result["findings"]
        # existing comments, minus the ones this review posted itself
        ours = {str(r_.get("id")) for x in todo for r_ in x.get("posted_refs") or []}
        existing = [c for c in pr.get("comments") or [] if str(c.get("thread")) not in ours]
        for i, f in enumerate(todo):
            self._update(review_id, step=f"checking findings against the code ({i + 1}/{len(todo)})")
            if not f.get("decision"):  # a posted finding would only match its own comment
                self._check_duplicate(client, f, existing)
            if not f.get("file"):
                f["verification"] = {"verdict": "not_checked", "reason": "A general comment, not tied to a file."}
                kept.append(f)
                continue
            lines = lines_of(f["file"])
            if not lines:
                f["verification"] = {"verdict": "unsure", "reason": "The file's latest version couldn't be read."}
                kept.append(f)
                continue
            at = f.get("line")
            quote = (f.get("evidence") or "").strip().splitlines()
            if not at and quote:  # find the quoted line in the file
                probe = quote[0].strip()[:60]
                at = next((n + 1 for n, l in enumerate(lines) if probe and probe in l), None)
            names = _code_names(" ".join([f.get("title", ""), f.get("comment", ""), f.get("rationale", ""),
                                          f.get("evidence", "")]))
            code = _windows(lines, at, names, VERIFY_FILE_CHARS)
            others, used = [], 0
            for path in changed:
                if path == f["file"] or used > VERIFY_OTHER_CHARS or len(others) >= 6:
                    continue
                olines = lines_of(path)
                defs = [n for n in names if any(re.search(DEFINES.replace("{n}", re.escape(n)), l) for l in olines)]
                if defs:
                    chunk = _windows(olines, None, defs, VERIFY_OTHER_CHARS - used, 0)
                    used += len(chunk)
                    others.append(f"### {path}\n{chunk}")
            prompt = (f"PR: {pr.get('title', '')}\n\nFinding ({f['severity']}) on {f['file']}"
                      f"{':' + str(f['line']) if f.get('line') else ''}: {f['title']}\n"
                      f"Comment: {f['comment']}\nReasoning: {f.get('rationale', '')}\n"
                      + (f"Evidence quoted: {f['evidence']}\n" if f.get("evidence") else "")
                      + (f"Impact claimed: {f['impact']}\n" if f.get("impact") else "")
                      + f"\nCode in {f['file']} at the PR's latest commit (line numbers on the left):\n{code}\n"
                      + ("\nDefinitions in other changed files:\n" + "\n\n".join(others) + "\n" if others else "")
                      + (f"\nRepository conventions:\n{_conventions_text(pr['conventions'])[:6000]}\n"
                         if pr.get("conventions") else ""))
            try:
                out = _json(self._llm(client, prompt, VERIFY_SYSTEM, model, 700, "review_verify", endpoint))
            except (ReviewError, httpx.HTTPError) as e:
                f["verification"] = {"verdict": "unsure", "reason": f"The check failed: {e}"[:300]}
                kept.append(f)
                continue
            answer = str(out.get("problem_exists") or out.get("verdict") or "").lower()
            verdict = {"yes": "confirmed", "no": "refuted", "confirmed": "confirmed", "refuted": "refuted"}.get(answer, "unsure")
            f["verification"] = {"verdict": verdict, "reason": str(out.get("reason") or "")[:800], "checked": time.time()}
            dup = f.get("duplicate")
            if dup and dup["closed"] and verdict == "confirmed":
                dup["still_there"] = True  # raised before and marked fixed, but the code still shows it
            sev = out.get("severity")
            order = {x: n for n, x in enumerate(SEVERITIES)}
            if verdict != "refuted" and sev in order and order[sev] > order[f["severity"]]:
                f["verification"]["severity_before"] = f["severity"]
                f["severity"] = sev
            if verdict == "refuted" and not f.get("decision"):  # never hide something already posted
                dropped.append(f)
            else:
                kept.append(f)
        order = {x: n for n, x in enumerate(SEVERITIES)}
        kept.sort(key=lambda x: order[x["severity"]])
        result["findings"], result["dropped"], result["verified"] = kept, dropped, True
        return result

    def _check_duplicate(self, client, f: dict, comments: list[dict]) -> None:
        """Is this finding a point someone (including you) already raised on the PR? Only asked when there are existing
        comments near it, with the cheaper planning model. Sets f["duplicate"] and, for an open thread,
        f["already_raised_by"] (so it's unticked); a thread marked fixed whose problem is still there is noted."""
        near = _nearby_comments(f, comments)
        if not near:
            return
        listing = "\n\n".join(f"{i + 1}. {c['author']} on {c.get('path') or 'the PR'}"
                                f"{':' + str(c['line']) if c.get('line') else ''}"
                                f"{', thread ' + c['status'] if c.get('status') else ''}:\n{c['text'][:1500]}"
                                for i, c in enumerate(near))
        prompt = (f"New finding on {f.get('file') or 'the PR as a whole'}{':' + str(f['line']) if f.get('line') else ''}: "
                  f"{f.get('title', '')}\n{f.get('comment', '')}\n\nComments already on the PR:\n{listing}")
        try:
            out = _json(self._llm(client, prompt, DUPLICATE_SYSTEM, self.settings_fn().get("planner_model", ""), 300,
                                  "review_verify"))
        except (ReviewError, httpx.HTTPError) as e:
            log.warning("duplicate check failed: %s", e)
            return
        n = out.get("same_as")
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= len(near):
            return
        c = near[n - 1]
        status = (c.get("status") or "").lower()
        closed = status in ("fixed", "closed", "wontfix", "bydesign", "resolved")
        f["duplicate"] = {"by": c["author"], "thread": c["thread"], "status": c.get("status") or "", "closed": closed,
                          "url": c.get("url", ""), "reason": str(out.get("reason") or "")[:300]}
        if not closed:
            f["already_raised_by"] = c["author"]

    def verify_again(self, review_id: str) -> None:
        """Check an existing review's findings against the code (in the background)."""
        review = self.get(review_id)
        if review["status"] != "done":
            raise ReviewError("the review hasn't finished")
        self._update(review_id, status="running", step="checking findings against the code")
        threading.Thread(target=self._verify_job, args=(review_id,), daemon=True).start()

    def _verify_job(self, review_id: str) -> None:
        review = self.get(review_id)
        ref = parse_pr(review["pr_url"])
        try:
            with httpx.Client(timeout=60, trust_env=False) as client:
                host = self._host(ref)
                pr = host.fetch(client, ref)
                pr["conventions"] = self._conventions(client, host, ref, pr)
                result = self._verify(client, host, ref, pr, review["result"], review_id)
            self._update(review_id, result=result, status="done", step="done")
        except Exception as e:
            log.error("checking review %s failed:\n%s", review_id, traceback.format_exc())
            self._update(review_id, status="done", step="done",
                         error=f"Checking the findings failed: {e}"[:1000])

    def restore(self, review_id: str, finding_id: str) -> dict:
        """Bring back a finding the check dropped."""
        review = self.get(review_id)
        result = review["result"]
        f = next((x for x in result.get("dropped") or [] if x["id"] == finding_id), None)
        if not f:
            raise ReviewError("no such dropped finding")
        result["dropped"] = [x for x in result["dropped"] if x["id"] != finding_id]
        f["restored"] = True
        result["findings"].append(f)
        self._update(review_id, result=result)
        return f

    def _gather(self, client, pr: dict, repo: dict | None, plan: dict, sources: dict | None = None) -> list[dict]:
        sources = sources or {"notes": True, "messages": True, "work": True, "code": True}
        kinds = {k for g, ks in SOURCE_GROUPS.items() if sources.get(g) for k in ks}
        known = {k for ks in SOURCE_GROUPS.values() for k in ks}
        wanted = lambda kind: kind in kinds or (kind not in known and sources.get("notes"))
        searching = any(sources.get(g) for g in SOURCE_GROUPS)
        limit = 6 if all(sources.get(g) for g in SOURCE_GROUPS) else 12  # fetch more when some kinds are left out
        queries = [q for q in plan.get("note_queries") or [] if isinstance(q, str)][:6]
        queries = ([pr["title"]] + queries) if searching else []
        people = [p for p in plan.get("people") or [] if isinstance(p, str)][:4] if searching else []
        seen, context, used = set(), [], 0
        for q in queries:
            r = self._search(client, "search", q=q, limit=limit)
            for hit in r.get("results", []):
                sid = hit["section_id"]
                if sid in seen or not wanted(hit.get("kind", "")):
                    continue
                seen.add(sid)
                text = self._section_text(client, hit)
                if not text or used + len(text) > MAX_CONTEXT_CHARS:
                    continue
                used += len(text)
                context.append({"label": f"S{len(context) + 1}", "kind": hit["kind"], "title":
                                f"{hit['title']}{' > ' + hit['heading'] if hit['heading'] else ''}",
                                "date": hit["date"], "people": hit["people"], "note_id": hit["note_id"],
                                "section_id": sid, "query": q, "text": text})
        for p in people:
            r = self._search(client, "search", q=pr["title"], person=p, limit=6)
            for hit in r.get("results", []):
                if hit["section_id"] in seen or not wanted(hit.get("kind", "")):
                    continue
                seen.add(hit["section_id"])
                text = self._section_text(client, hit)
                if text and used + len(text) <= MAX_CONTEXT_CHARS:
                    used += len(text)
                    context.append({"label": f"S{len(context) + 1}", "kind": hit["kind"], "title": hit["title"],
                                    "date": hit["date"], "people": hit["people"], "note_id": hit["note_id"],
                                    "section_id": hit["section_id"], "query": f"person: {p}", "text": text})
        code_used = 0
        for q in [q for q in plan.get("code_queries") or [] if isinstance(q, str)][:4] if sources.get("code") else []:
            r = self._search(client, "code/search", q=q, limit=4)
            for f in r.get("results", []):
                if repo and f["repo"] == repo["key"] and any(x["path"] == f["path"] for x in pr["files"]):
                    continue  # already in the diff
                text = "\n".join(sn["text"] for sn in f["snippets"])[:2500]
                if code_used + len(text) > MAX_CODE_CONTEXT_CHARS:
                    break
                code_used += len(text)
                context.append({"label": f"S{len(context) + 1}", "kind": "code", "title": f"{f['repo_label']}: {f['path']}",
                                "date": "", "people": [], "url": f["url"], "repo": f["repo"], "path": f["path"],
                                "query": q, "text": text})
        if repo and self.repositories and sources.get("code"):
            related = [r for r in self.repositories.repos(repo["org"]) if r["searchable"] and r["key"] != repo["key"]
                       and repo["project"] and r["project"].lower() == repo["project"].lower()]
            for r in related[:5]:
                context.append({"label": f"S{len(context) + 1}", "kind": "repository", "title": r["label"],
                                "date": "", "people": [], "query": "same project",
                                "text": f"{r['full_name']}: project {r['project']} {r['version']}, status {r['status']}. "
                                        f"{r['description']}"})
        return context

    def _section_text(self, client, hit) -> str:
        note = self._search(client, f"notes/{urllib.parse.quote(hit['note_id'], safe='')}")
        for sec in note.get("sections", []):
            if sec["section_id"] == hit["section_id"]:
                extra = [e["text"] for e in note.get("enrichment", [])
                         if e["section_id"] == sec["section_id"] and e["enricher"] in ("ocr", "summaries")]
                return (sec["text"] + ("\n" + "\n".join(extra) if extra else ""))[:3000]
        return hit.get("snippet", "")

    @staticmethod
    def _clean(result: dict, valid: dict[str, set[int]], rules: list[dict], context: list[dict]) -> dict:
        labels = {c["label"] for c in context}
        findings = []
        for f in result.get("findings") or []:
            if not isinstance(f, dict) or not isinstance(f.get("comment"), str) or not f["comment"].strip():
                continue
            path = f.get("file") if isinstance(f.get("file"), str) else None
            line = f.get("line") if isinstance(f.get("line"), int) and not isinstance(f.get("line"), bool) else None
            if path and path not in valid:
                path, line = None, None
            if path and line and line not in valid[path]:
                line = None  # not part of the diff: post on the file / in the review body
            rule = f.get("rule") if isinstance(f.get("rule"), int) and 1 <= f.get("rule") <= len(rules) else None
            findings.append({
                "id": uuid.uuid4().hex[:8], "file": path, "line": line,
                "severity": f.get("severity") if f.get("severity") in SEVERITIES else "minor",
                "rule": rule, "title": str(f.get("title") or "")[:200], "comment": f["comment"].strip()[:4000],
                "rationale": str(f.get("rationale") or "")[:4000],
                "evidence": str(f.get("evidence") or "")[:2000],
                "impact": str(f.get("impact") or "")[:1000],
                "already_raised_by": (str(f["already_raised_by"])[:120]
                                      if f.get("already_raised_by") not in (None, "", "null") else None),
                "sources": [s for s in f.get("sources") or [] if s in labels],
            })
        order = {s: i for i, s in enumerate(SEVERITIES)}
        findings.sort(key=lambda x: order[x["severity"]])
        return {"summary": str(result.get("summary") or "")[:3000],
                "risk": result.get("risk") if result.get("risk") in ("low", "medium", "high") else "medium",
                "overall_comment": str(result.get("overall_comment") or "")[:4000], "findings": findings}

    def post(self, review_id: str, selections: list[dict], overall: str) -> dict:
        review = self.get(review_id)
        if review["status"] != "done":
            raise ReviewError("the review hasn't finished")
        result = review["result"]
        by_id = {f["id"]: f for f in result["findings"]}
        comments, chosen = [], []
        for sel in selections:
            f = by_id.get(sel.get("id"))
            if not f:
                raise ReviewError("unknown finding")
            text = sel.get("comment", f["comment"])
            if not isinstance(text, str) or not text.strip():
                raise ReviewError("a selected comment is empty")
            comments.append({"file": f["file"], "line": f["line"], "comment": text.strip()})
            chosen.append(f)
        if not comments and not (overall or "").strip():
            raise ReviewError("select at least one comment, or write an overall comment")
        ref = parse_pr(review["pr_url"])
        with httpx.Client(timeout=60, trust_env=False) as client:
            host = self._host(ref)
            pr = host.fetch(client, ref) if ref["host"] == "github" else {"url": review["pr"]["url"]}
            out = host.post(client, ref, pr, (overall or "").strip(), comments)
            me = review.get("me") or {}
            if not me:
                try:
                    me = host.me(client)
                except ReviewError:
                    me = {}
        now = time.time()
        for f, c, posted_ref in zip(chosen, comments, out["refs"]):
            f["decision"] = "edited" if c["comment"] != f["comment"] else "posted"
            f["final_comment"] = c["comment"]
            f.setdefault("posted_refs", []).append(posted_ref)
            f["posted_at"] = now
        record = review["posted"] + [{"at": now, "comments": comments, "overall": overall, "result": out}]
        self._update(review_id, posted=record, result=result, watch=1, me=me)
        self.wake.set()
        return {"posted": len(comments) + (1 if (overall or "").strip() else 0), "url": out.get("url")}

    # ---- the reviewer's own judgment (training data)

    def rate(self, review_id: str, finding_id: str, rating: str | None, note: str = "") -> dict:
        if rating not in ("up", "down", None):
            raise ReviewError("rating must be up, down or empty")
        review = self.get(review_id)
        f = next((x for x in review["result"].get("findings", []) if x["id"] == finding_id), None)
        if not f:
            raise ReviewError("unknown finding")
        f["rating"], f["rating_note"] = rating, (note or "")[:2000]
        self._update(review_id, result=review["result"])
        return f

    def set_watch(self, review_id: str, watch: bool) -> None:
        self._own(review_id)
        self._update(review_id, watch=int(bool(watch)))
        self.wake.set()

    # ---- watching posted reviews for replies

    def watch_loop(self) -> None:
        while True:
            minutes = max(1, int(self.settings_fn().get("watch_minutes", 5)))
            try:
                self.check_all()
            except Exception:
                log.exception("checking watched reviews failed")
            self.wake.wait(minutes * 60)
            self.wake.clear()

    def check_all(self) -> int:
        ids = self.data.ids(self.user, watched_only=True)
        new = 0
        for review_id in ids:
            try:
                new += self.check(review_id)
            except ReviewError as e:
                log.warning("watching review %s: %s", review_id, e)
        if new:
            self.on_change("reviews")
        return new

    def check(self, review_id: str) -> int:
        review = self.get(review_id)
        ref = parse_pr(review["pr_url"])
        started = time.time()
        since = review.get("last_checked") or review["created"]
        since_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since - 300))
        with httpx.Client(timeout=60, trust_env=False) as client:
            host = self._host(ref)
            me = review.get("me") or host.me(client)
            state = host.poll(client, ref, since_iso)
        # which posted comments / threads belong to which finding
        mine = {}
        for f in review["result"].get("findings", []):
            for r in f.get("posted_refs") or []:
                mine[str(r.get("id"))] = f["id"]
        for p in review["posted"]:
            ov = (p.get("result") or {}).get("overall")
            if ov:
                mine.setdefault(str(ov.get("id")), "")
        my_ids = {str(me.get("id")), me.get("login", ""), me.get("name", "")} - {""}
        is_me = lambda c: c["author_id"] in my_ids or c["author"] in my_ids
        # threads: comments grouped by thread, oldest first; yours are the ones posted from here or that you wrote in
        threads: dict[str, list] = {}
        for c in state["comments"]:
            if c.get("thread_key"):
                threads.setdefault(c["thread_key"], []).append(c)
        for cs in threads.values():
            cs.sort(key=lambda c: c.get("created") or "")
        my_threads = {k for k, cs in threads.items() if k in mine or any(is_me(c) for c in cs)}
        first_mine = {k: min((c.get("created") or "" for c in cs if is_me(c)), default="") for k, cs in threads.items()}
        events = []
        for c in state["comments"]:
            if is_me(c):
                continue
            k = c.get("thread_key")
            if k in my_threads:
                if first_mine[k] and (c.get("created") or "") < first_mine[k]:
                    continue  # said before you joined the thread
                events.append({"event_id": c["id"], "kind": "reply", "finding_id": mine.get(k, ""),
                               "author": c["author"], "body": c["body"][:8000], "url": c.get("url", ""),
                               "data": {k2: c.get(k2) for k2 in ("kind", "raw_id", "thread", "in_reply_to", "path",
                                                                  "line", "thread_key")}})
                continue
            target = str(c.get("in_reply_to") or c.get("thread") or "")
            finding = mine.get(target, mine.get(str(c.get("thread") or ""), None))
            is_reply = finding is not None or (c["kind"] == "thread_comment" and str(c.get("thread")) in mine)
            if c["kind"] == "thread_comment" and not is_reply and c["raw_id"] != 1:
                continue  # later comments in other people's threads: only the opening comment is news
            events.append({"event_id": c["id"], "kind": "reply" if is_reply else "comment", "finding_id": finding or "",
                           "author": c["author"], "body": c["body"][:8000], "url": c.get("url", ""),
                           "data": {k: c.get(k) for k in ("kind", "raw_id", "thread", "in_reply_to", "path", "line")}})
        statuses = {str(t["id"]): t for t in state["threads"]}
        for t in state["threads"]:
            if str(t["id"]) in my_threads and t["status"] not in ("active", "", None):
                events.append({"event_id": f"status:{t['id']}:{t['status']}", "kind": "thread_status",
                               "finding_id": mine.get(str(t["id"]), ""), "author": "", "body": f"Thread marked {t['status']}",
                               "url": "", "data": {"thread": t["id"], "status": t["status"], "thread_key": str(t["id"])}})
        if state["state"] and state["state"] != review.get("pr_state"):
            if review.get("pr_state") or state["state"] not in ("open", "active"):
                events.append({"event_id": f"state:{state['state']}", "kind": "state", "finding_id": "",
                               "author": "", "body": f"Pull request {state['state']}", "url": review["pr"].get("url", ""),
                               "data": {"state": state["state"]}})
        added = self._add_events(review_id, events)
        self._save_threads(review_id, threads, my_threads, statuses, mine, is_me, review["pr"].get("url", ""))
        try:
            self.assess_threads(review_id, ref, state.get("head", ""))
        except (ReviewError, httpx.HTTPError) as e:
            log.warning("judging threads on review %s: %s", review_id, e)
        fields = {"last_checked": started, "pr_state": state["state"], "me": me}
        if state["state"] in ("merged", "closed", "completed", "abandoned"):
            closed_at = next((e["created"] for e in self.events(review_id) if e["kind"] == "state"), started)
            if started - closed_at > WATCH_DAYS_AFTER_CLOSE * 86400:
                fields["watch"] = 0
        self._update(review_id, **fields)
        if added:
            self._notify(review, added)
        return len(added)

    def _save_threads(self, review_id, threads, my_threads, statuses, mine, is_me, pr_url) -> None:
        rows = []
        for k in my_threads:
            cs = threads.get(k, [])
            t = statuses.get(k, {})
            comments = [{"author": c["author"], "mine": bool(is_me(c)), "body": c["body"][:4000],
                         "created": c.get("created") or "", "event_id": c["id"]} for c in cs]
            rows.append({"thread": k, "comments": comments, "status": str(t.get("status") or ""),
                         "last_activity": max([c["created"] for c in comments] + [""]) + "|" + str(t.get("status") or ""),
                         "path": t.get("path") or next((c.get("path") for c in cs if c.get("path")), "") or "",
                         "line": t.get("line") or next((c.get("line") for c in cs if c.get("line")), None),
                         "finding_id": mine.get(k, "")})
        self.data.save_threads(review_id, rows)

    def threads(self, review_id: str) -> list[dict]:
        return self.data.threads(review_id)

    def assess_threads(self, review_id: str, ref: dict, head: str) -> int:
        """Judge each of your threads that changed since it was last judged."""
        todo = [t for t in self.threads(review_id) if t["last_activity"] != t["assessed_for"]]
        if not todo:
            return 0
        review = self.get(review_id)
        findings = {f["id"]: f for f in review["result"].get("findings", [])}
        endpoint, model = self._model_of(review_id)
        done = 0
        with httpx.Client(timeout=60, trust_env=False) as client:
            host = self._host(ref)
            files: dict[str, str] = {}
            for t in todo:
                cs, status = t["comments"], (t["status"] or "").lower()
                others = [c for c in cs if not c["mine"]]
                if cs and cs[-1]["mine"] and status not in RESOLVED_STATES:
                    verdict = {"verdict": "waiting", "reason": "You replied last; waiting on them.", "evidence": None}
                elif not others and status not in RESOLVED_STATES:
                    verdict = {"verdict": "waiting", "reason": "No reply yet.", "evidence": None}
                else:
                    code = ""
                    if t["path"] and head:
                        if t["path"] not in files:
                            try:
                                files[t["path"]] = host.file_text(client, ref, t["path"], head) or ""
                            except ReviewError:
                                files[t["path"]] = ""
                        lines = files[t["path"]].splitlines()
                        if lines:
                            at = int(t["line"] or 1)
                            lo, hi = (max(1, at - 40), min(len(lines), at + 40)) if t["line"] else (1, min(len(lines), 160))
                            code = "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(lo, hi + 1))
                        elif t["path"] in files:
                            code = "(the file no longer exists at the PR's latest commit)"
                    f = findings.get(t["finding_id"])
                    convo = "\n\n".join(f"{'ME' if c['mine'] else c['author']} ({c['created'][:16]}):\n{c['body']}" for c in cs)
                    prompt = (f"Pull request: {review['title']}\n"
                              f"Thread on {t['path'] or 'the PR as a whole'}{':' + str(t['line']) if t['line'] else ''}"
                              f", status: {t['status'] or 'active'}\n"
                              + (f"My original finding: {f['title']}. Private reasoning: {f.get('rationale', '')}\n" if f else "")
                              + f"\nConversation (ME is the reviewer):\n{convo}\n\n"
                              + (f"Current code at the PR's latest commit ({t['path']}):\n{code}\n" if code
                                 else "No code available for this thread.\n"))
                    try:
                        out = _json(self._llm(client, prompt, THREAD_SYSTEM, model, 600, "review_threads", endpoint))
                    except ReviewError as e:
                        log.warning("judging thread %s: %s", t["thread"], e)
                        continue
                    v = str(out.get("verdict") or "").lower()
                    verdict = {"verdict": v if v in ("resolved", "check", "reply") else "check",
                               "reason": str(out.get("reason") or "")[:500],
                               "evidence": (str(out["evidence"])[:600] if out.get("evidence") not in (None, "", "null")
                                            else None)}
                self.data.assess_thread(review_id, t["thread"], verdict, t["last_activity"], time.time())
                done += 1
        return done

    def _add_events(self, review_id: str, events: list[dict]) -> list[dict]:
        return self.data.add_events(review_id, events, time.time())

    def _notify(self, review: dict, added: list[dict]) -> None:
        url = self.settings_fn().get("notify_webhook", "")
        news = [e for e in added if e["kind"] != "my_reply"]
        if not url or not news:
            return
        lines = [f"{e['author'] or 'PR'}: {e['body'][:200]}" for e in news[:5]]
        text = f"{len(news)} new on your review of \"{review['title']}\"\n" + "\n".join(lines)
        if not self.settings_fn().get("focus_notify_details"):  # the same choice as Focus alerts: no names or text
            text = f"{len(news)} new on one of your PR reviews"
        try:
            with httpx.Client(timeout=15, trust_env=False) as client:
                if "ntfy" in url:
                    client.post(url, content=text.encode(), headers={"Title": "PR review activity"})
                else:
                    client.post(url, json={"text": text})
        except httpx.HTTPError as e:
            log.warning("notification webhook failed: %s", e)

    # ---- answering replies

    def draft_reply(self, review_id: str, event_id: str) -> dict:
        review = self.get(review_id)
        e = next((x for x in review["events"] if x["event_id"] == event_id), None)
        if not e:
            raise ReviewError("unknown event")
        f = next((x for x in review["result"].get("findings", []) if x["id"] == e["finding_id"]), None)
        thread = [x for x in review["events"] if x["finding_id"] and x["finding_id"] == e["finding_id"]
                  and x["created"] <= e["created"]]
        t = next((x for x in review.get("threads", []) if x["thread"] == str(e["data"].get("thread_key") or "")), None)
        if t:  # the full thread, including comments you wrote on the host
            thread = [{"author": "you" if c["mine"] else c["author"], "body": c["body"], "event_id": c["event_id"]}
                      for c in t["comments"] if c["event_id"] != event_id]
            if not f and t["comments"] and t["comments"][0]["mine"]:
                f = {"file": t["path"], "line": t["line"], "comment": t["comments"][0]["body"], "rationale": ""}
        ctx = self._context_text(review_id)
        ctx_text = "\n\n".join(f"[{c['label']}] {c['kind']} | {c['title']} | {c.get('date', '')}\n{c['text']}"
                                for c in ctx)[:MAX_CONTEXT_CHARS]
        prompt = (f"PR: {review['title']}\n"
                  + (f"Your comment ({f['file'] or 'general'}{':' + str(f['line']) if f and f['line'] else ''}):\n"
                     f"{f.get('final_comment') or f['comment']}\nYour private reasoning then: {f['rationale']}\n\n" if f else "")
                  + "Conversation since:\n" + "\n".join(f"{x['author'] or 'you'}: {x['body']}" for x in thread
                                                          if x is not e and x.get("event_id") != event_id)
                  + f"\n\nNew message from {e['author']}:\n{e['body']}\n\nPrivate context:\n{ctx_text}")
        with httpx.Client(timeout=60, trust_env=False) as client:
            endpoint, model = self._model_of(review_id)
            out = _json(self._llm(client, prompt, REPLY_SYSTEM, model, 1500, "review_replies", endpoint))
        return {"reply": str(out.get("reply") or "").strip(), "rationale": str(out.get("rationale") or "")}

    def reply(self, review_id: str, event_id: str, text: str, drafted: str = "") -> dict:
        if not isinstance(text, str) or not text.strip():
            raise ReviewError("the reply is empty")
        review = self.get(review_id)
        e = next((x for x in review["events"] if x["event_id"] == event_id), None)
        if not e:
            raise ReviewError("unknown event")
        ref = parse_pr(review["pr_url"])
        with httpx.Client(timeout=60, trust_env=False) as client:
            out = self._host(ref).reply(client, ref, {**e["data"], **{"kind": e["data"].get("kind")}}, text.strip())
        self._add_events(review_id, [{"event_id": f"mine:{out.get('id') or uuid.uuid4().hex[:8]}", "kind": "my_reply",
                                      "finding_id": e["finding_id"], "author": "", "body": text.strip(),
                                      "url": out.get("url", ""), "data": {"in_reply_to_event": event_id,
                                                                          "drafted": drafted or ""}}])
        self.data.mark_seen(review_id, event_id)
        return out

    # ---- training data

    def export(self):
        """One JSON line per finding: the inputs, the model's output, what the reviewer did with it, and what
        happened next on the PR. For evaluating and improving the review process later."""
        ids = self.data.ids(self.user)
        for review_id in ids:
            r = self.get(review_id)
            ctx = self._context_text(review_id)
            base = {"review_id": review_id, "pr_url": r["pr_url"], "repo": r["repo_key"], "title": r["title"],
                    "pr": r["pr"], "focus": r["focus"], "models": r["models"], "rules": r["result"].get("rules", []),
                    "context": ctx, "summary": r["result"].get("summary"), "risk": r["result"].get("risk"),
                    "pr_state": r.get("pr_state"), "created": r["created"]}
            for f in r["result"].get("findings", []) + [
                    dict(x, decision="dropped_by_check") for x in r["result"].get("dropped", [])]:
                conv = [{k: e[k] for k in ("kind", "author", "body", "created")} | {"drafted": e["data"].get("drafted")}
                        for e in r["events"] if e["finding_id"] == f["id"]]
                yield json.dumps({**base, "finding": {k: f.get(k) for k in (
                    "file", "line", "severity", "rule", "title", "comment", "rationale", "evidence", "impact",
                    "already_raised_by", "duplicate", "sources", "verification", "restored")},
                    "decision": f.get("decision", "not_posted"), "final_comment": f.get("final_comment"),
                    "rating": f.get("rating"), "rating_note": f.get("rating_note"), "conversation": conv},
                    ensure_ascii=False) + "\n"
