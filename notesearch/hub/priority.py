"""Focus: one ranked list of what is waiting on you, with your own ordering on top.

Candidates:
- open checklist items and Note Station to-dos (from the server's to-do API)
- replies and comments on your posted PR reviews that you haven't seen
- recent emails and Teams chats from others that look like requests to you

Each gets a score from 0 to 100 with reasons:
- dates: due dates, dates written in the text, age
- wording: urgent words, requests
- people you mark as important
- someone waiting on you
- optionally, an AI assessment of urgency and importance

Your changes are kept per item and win over the computed score: a priority set by hand, a position from reordering,
pinned, snoozed, or done.
"""
from __future__ import annotations

import copy
import hashlib
import html
import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta

import httpx

from .. import users
from ..users import OWNER

log = logging.getLogger("notesearch.hub")

BANDS = (("P1", 70), ("P2", 45), ("P3", 25), ("P4", 0))
BAND_SCORE = {"P1": 85.0, "P2": 57.0, "P3": 35.0, "P4": 15.0}
CARRY_DAYS = 3650  # carrying Focus over to moved to-dos looks at open to-dos from this many days (search lists 200 at most)
URGENT_WORDS = ["urgent", "asap", "as soon as possible", "immediately", "blocker", "blocking", "outage", "incident", "prod down",
                "sev1", "sev 1", "p0", "p1", "escalat", "critical", "deadline", "overdue", "customer impact",
                "compliance", "audit", "security"]
# Production counts only when it's the subject and something is wrong with it: a sentence that names prod and a
# problem, and doesn't say prod is unaffected ("It doesn't change prod", "no impact on production").
PROD = re.compile(r"\b(prod|production|live site|live environment)\b", re.I)
# Strong words name a failure wherever they are in the sentence; weak ones ("missing", "issue", "slow") only when prod
# is the subject ("an issue in prod", "prod is slow"), so "the doc is missing a prod definition" doesn't count.
PROD_PROBLEM = re.compile(r"\b(down|broken|broke|breaking|fail(s|ed|ing|ure|ures)?|errors?|erroring|exceptions?|outage|"
                          r"incident|not working|isn'?t working|degraded|crash(ed|es|ing)?|5\d\ds?|timeouts?|"
                          r"timing out|hotfix|roll(ed)? ?back|alarm|paged|on fire)\b", re.I)
PROD_WEAK = re.compile(r"\b(issues?|problems?|bugs?|impact(ed)?|affected|stuck|missing|wrong|alerts?|"
                       r"spik(e|ed|ing)|slow(ness)?)\b", re.I)
PROD_SUBJECT = re.compile(r"\b(in|on|from|hit(ting)?|hits) (the )?(prod|production|live site)\b|"
                          r"\b(prod|production|live site) (is|are|was|were|has|have|keeps?|seems?|looks?)\b", re.I)
PROD_SAFE = re.compile(r"\b(no|not|never|neither|nor|without|nothing|doesn'?t|does not|don'?t|won'?t|isn'?t|"
                       r"aren'?t|wasn'?t|didn'?t|hasn'?t|haven'?t|safe|unaffected|unchanged)\b", re.I)


def prod_problem(text: str) -> str | None:
    """The first sentence that reports something wrong in production, or None."""
    for sentence in re.split(r"(?<=[.!?])\s+|\s+/\s+|\n+", text):
        if PROD.search(sentence) and not PROD_SAFE.search(sentence) and (
                PROD_PROBLEM.search(sentence) or (PROD_WEAK.search(sentence) and PROD_SUBJECT.search(sentence))):
            return sentence.strip()
    return None


# "to escalate", "escalate when ...", "escalation process": instructions, not something escalated
PROCEDURAL = re.compile(r"\bto escalate\b|\bescalate (when|if|to)\b|\bescalation (path|process|policy|procedure|"
                        r"matrix|steps|contacts?|plan)\b", re.I)


def restates(reason: str, title: str) -> bool:
    """A reason that mostly repeats the item's own words (a summary of the task, not why it matters)."""
    wr = set(re.findall(r"[a-z0-9]{3,}", reason.lower())) - STEP_STOP
    wt = set(re.findall(r"[a-z0-9]{3,}", title.lower())) - STEP_STOP
    return bool(wr) and len(wr & wt) / len(wr) >= 0.6


def same_step(a: str, b: str) -> bool:
    """Two next steps that say the same thing (most of their words in common)."""
    wa, wb = (set(re.findall(r"[a-z0-9]{3,}", t.lower())) - STEP_STOP for t in (a, b))
    if not wa or not wb:
        return False
    return len(wa & wb) / len(wa | wb) >= 0.6 or (min(len(wa), len(wb)) >= 3 and (wa <= wb or wb <= wa))


STEP_STOP = {"the", "and", "for", "with", "into", "that", "this", "all", "any", "are", "will", "can", "from", "possible",
             "soon", "everything", "relevant", "materials", "get", "make", "sure", "need", "needs"}


REQUEST = re.compile(r"\b(can you|could you|would you|please|need you|need your|action required|your approval|"
                     r"approve|sign off|review|let me know|thoughts\?|when can|by (today|tomorrow|eod|eow|monday|"
                     r"tuesday|wednesday|thursday|friday))\b|\?\s*$", re.I | re.M)
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]

SUMMARY_SYSTEM = ("You help a busy engineering leader decide whether to open a message now. Say briefly what the other "
                  "people want from them, if anything, and any deadline. Be concrete and use names. Return JSON only.")
CHAT_LINE = re.compile(r"^(\d\d:\d\d) ([^:]{1,80}): (.*)$")
CONTEXT_LINES = 60
AI_EVERY = 600
SIGNAL_RULES = "1"  # bump when the request rules change: stored message facts are worked out again
SMALL_CHAT = 3  # chats with more people than this count for Focus only when someone tags you ...
# ... or when they report an outage (ranked high while it's fresh) ...
OUTAGE_WORDS = re.compile(r"\b(outages?|incidents?|prod(uction)? (is )?down|sev ?1|p0|customer impact)\b", re.I)
# ... or, at the bottom, when someone asks the group for something (a real ask, not a status update that says
# "review")
GROUP_ASK = re.compile(r"\b(can|could|would) (you|someone|somebody|anyone|y'?all|you all|we)\b|\bplease\b|"
                       r"\bneeds? (a |another |your )?(review|reviewer|reviews|approval|eyes|someone)\b|\bptal\b|"
                       r"\btake a look\b|\banyone\b[^?]*\?", re.I)
# Teams channels the agent copies (setting teams_channels) are alert channels: a post counts only as an alert that
# fired (an outage word, "Alert '<name>' was fired", "urgent action required", a failure), and one resolved later the
# same day ("Alert '<name>' was resolved") drops out
ALERT_WORDS = re.compile(r"\balert\b.{0,160}\b(fired|triggered|activated)\b|\burgent action required\b|"
                         r"\b(failures?|failing|failed|unhealthy|degraded)\b", re.I)
ALERT_NAME = re.compile(r"\balert\s+['\u2018\u2019\"]([^'\u2018\u2019\"\n]{1,160})['\u2018\u2019\"]\s+(?:was|has been|is)\s+"
                        r"(fired|triggered|activated|resolved|deactivated)", re.I)


def active_alerts(lines: list[str]) -> tuple[list[str], list[str]]:
    """An alert channel's posts (oldest first, card lines indented under them): the lines that report an alert still
    firing, and the names of those alerts."""
    state: dict[str, tuple[str, str]] = {}  # alert name -> (fired | resolved, the line)
    unnamed = []
    for l in lines:
        text = l.split(":", 2)[-1] if re.match(r"^\d\d:\d\d ", l) else l
        m = ALERT_NAME.search(text)
        if m:
            state[m.group(1).strip()] = ("resolved" if m.group(2).lower() in ("resolved", "deactivated") else "fired", l)
        elif re.match(r"^\d\d:\d\d ", l) and (ALERT_WORDS.search(text) or OUTAGE_WORDS.search(text)):
            unnamed.append(l)
    named = [(n, l) for n, (st, l) in state.items() if st == "fired"]
    return [l for _, l in named] + unnamed, [n for n, _ in named]


# ... or, as a low-priority FYI, when they mention a blocker
BLOCKER_WORDS = re.compile(r"\b(blocker|blocking|blocked|critical|escalat\w*)\b", re.I)
AI_SYSTEM = ("You triage a senior engineering leader's incoming work. For each item, rate urgency (how soon it must be "
             "handled) and importance (impact on the business, people or delivery), each 1-5, and give a due date if "
             "the text implies one. The reason explains the ratings from evidence in the item, in at most 20 words: a "
             "deadline, who is waiting or blocked, what breaks or is at risk, or why it can wait. Never restate or "
             "summarize the task itself. Return JSON only.")
AI_VERSION = "2"  # part of each rating's cache key: a new prompt rates every item again


def _objects(text: str) -> list[dict]:
    """Every complete JSON object in a model's reply, in order (it sometimes writes several, or wraps them in prose)."""
    decoder, found, i = json.JSONDecoder(), [], 0
    while True:
        i = text.find("{", i)
        if i < 0:
            return found
        try:
            obj, end = decoder.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        if isinstance(obj, dict):
            found.append(obj)
        i = end


def due_from_text(text: str, written: date) -> date | None:
    """The earliest deadline written in the text, relative to the day it was written."""
    t = (text or "").lower()
    found = []
    if re.search(r"\b(today|tonight|eod|end of (the )?day|asap|immediately|right away)\b", t):
        found.append(written)
    if re.search(r"\btomorrow\b", t):
        found.append(written + timedelta(days=1))
    if re.search(r"\b(eow|end of (the )?week|this week)\b", t):
        found.append(written + timedelta(days=(4 - written.weekday()) % 7))
    if re.search(r"\bnext week\b", t):
        found.append(written + timedelta(days=7 - written.weekday()))
    for m in re.finditer(r"\b(?:by|on|before|due|until)\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", t):
        delta = (WEEKDAYS.index(m.group(1)) - written.weekday()) % 7 or 7
        found.append(written + timedelta(days=delta))
    for m in re.finditer(r"\b(?:by|on|before|due|until)\s+(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", t):
        year = int(m.group(3)) if m.group(3) else written.year
        year += 2000 if year < 100 else 0
        try:
            d = date(year, int(m.group(1)), int(m.group(2)))
            found.append(d if m.group(3) or d >= written - timedelta(days=30) else date(year + 1, d.month, d.day))
        except ValueError:
            pass
    for m in re.finditer(r"\b(?:by|on|before|due|until)\s+(" + "|".join(MONTHS) + r")[a-z]*\.?\s+(\d{1,2})\b", t):
        try:
            d = date(written.year, MONTHS.index(m.group(1)) + 1, int(m.group(2)))
            found.append(d if d >= written - timedelta(days=30) else date(written.year + 1, d.month, d.day))
        except ValueError:
            pass
    return min(found) if found else None


def band(score: float) -> str:
    return next(b for b, floor in BANDS if score >= floor)


class Priorities:
    def __init__(self, db, settings_fn, search_url: str, search_token: str, enricher_url: str, admin_token: str,
                 owner_names: list[str], reviews=None, today=None, user: int = OWNER):
        self.db, self.settings_fn, self.reviews, self.user = db, settings_fn, reviews, user
        self.search_url, self.search_token = search_url.rstrip("/"), search_token
        self.enricher_url, self.admin_token = enricher_url.rstrip("/"), admin_token
        self.owners = {o.strip().lower() for o in owner_names if o.strip()}
        self.today = today or (lambda: date.today())
        self._ai_running = threading.Lock()
        self._ai_last = 0.0  # at most one assessment call every AI_EVERY seconds, so page loads don't add cost
        self.reports = None  # automated reports in chats (reports.Reports), set by the app
        self.focus, self.items, self.review_data = db.repo("focus"), db.repo("items"), db.repo("reviews")
        self._signals_lock = threading.Lock()  # one refresh of the stored message facts at a time

    def _search_headers(self) -> dict:
        return users.headers(self.user, self.search_token) if self.search_token else {}

    def _enricher_headers(self) -> dict:
        return users.headers(self.user, self.admin_token)

    # ------------------------------------------------------------ next steps from meetings

    def my_names(self) -> list[str]:
        """Read from settings again only after they change (this runs for every next step)."""
        version = getattr(self.db, "settings_version", None)
        memo = getattr(self, "_my_names_memo", None)
        if version is None or memo is None or memo[0] != version:
            memo = self._my_names_memo = (version, [n.strip().lower() for n in self.settings_fn().get("my_names") or []
                                                    if n.strip()])
        return memo[1] or sorted(self.owners)

    def is_mine(self, owner: str | None) -> bool:
        if not owner:
            return False
        o = " ".join(owner.lower().replace(".", " ").split())
        if o in ("me", "i", "myself"):
            return True  # commitments in the user's own notes
        for n in self.my_names():
            if o == n or o.split()[0] == n or (" " in n and (o in n or n in o)):
                return True
        return False

    @staticmethod
    def step_key(item: dict) -> str:
        return "step:" + hashlib.sha1(f"{item['note_id']}|{item['text']}".encode()).hexdigest()[:16]

    def next_steps(self, days: int | None = 30, mine_only: bool = False) -> dict:
        try:
            headers = self._search_headers()
            r = httpx.get(f"{self.search_url}/api/v1/action-items", params={"days": days or "all"}, headers=headers,
                          timeout=30, trust_env=False)
            r.raise_for_status()
            items = r.json().get("items", [])
        except (httpx.HTTPError, ValueError) as e:
            log.warning("could not read meeting next steps: %s", e)
            items = []
        states = self._states()
        out = []
        for i in items:
            i["mine"] = self.is_mine(i.get("owner"))
            if mine_only and not i["mine"]:
                continue
            i["key"] = self.step_key(i)
            st = states.get(i["key"], {})
            i["done"] = bool(st.get("done"))
            out.append(i)
        return {"items": out, "my_names": self.my_names()}

    def _steps(self) -> list[dict]:
        days = int(self.settings_fn().get("priority_days", 30))
        steps = sorted(self.next_steps(days, mine_only=True)["items"], key=lambda i: (i["date"] or "", i["key"]))
        # merging repeats compares every step with every other: done again only when the steps change (a new search
        # snapshot, or your names)
        memo_key = hashlib.sha1(json.dumps([[i["key"], i["text"], i["date"], i.get("due"), i["meeting"],
                                             i["note_id"], i.get("section_id"), i.get("url"), i.get("quote")]
                                            for i in steps]).encode()).hexdigest()
        memo = getattr(self, "_steps_memo", None)
        if memo and memo[0] == memo_key:
            return copy.deepcopy(memo[1])
        out = []
        for i in steps:
            dup = next((o for o in out if same_step(o["title"], i["text"])), None)
            if dup:  # said again (in the same or a later meeting): one item, which remembers the others
                dup["extra"].setdefault("same_as", []).append(i["key"])
                if i["meeting"] != dup["extra"]["meeting"]:
                    dup["extra"].setdefault("also_from", []).append(i["meeting"])
                if i.get("due") and (not dup["due"] or i["due"] < dup["due"]):
                    dup["due"] = i["due"]
                continue
            out.append({"key": i["key"], "kind": "next_step", "title": i["text"],
                        "detail": f"from {i['meeting']}", "date": i["date"], "due": i.get("due"), "people": [],
                        "note_id": i["note_id"], "section_id": i.get("section_id") or "", "url": i.get("url") or "",
                        "waiting": False, "text": i.get("quote", ""), "extra": {"meeting": i["meeting"]}})
        self._steps_memo = (memo_key, copy.deepcopy(out))
        return out

    # ------------------------------------------------------------ candidates

    def _todos(self, days: int | None = None) -> list[dict]:
        days = days or int(self.settings_fn().get("priority_days", 30))
        try:
            headers = self._search_headers()
            r = httpx.get(f"{self.search_url}/api/v1/todos", params={"days": days, "limit": 200}, headers=headers,
                          timeout=30, trust_env=False)
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            log.warning("could not read to-dos for Focus: %s", e)
            return []
        out = []
        for i in data.get("items", []):
            out.append({"key": "todo:" + hashlib.sha1(f"{i['section_id']}|{i['text']}".encode()).hexdigest()[:16],
                        "kind": "todo", "title": i["text"], "detail": f"{i['title']}{' › ' + i['heading'] if i['heading'] else ''}",
                        "date": i["date"], "due": None, "people": [], "note_id": i["note_id"],
                        "section_id": i["section_id"], "url": "", "waiting": False,
                        "extra": {"earlier_copies": i.get("earlier_copies", 0)}})
        for t in data.get("todos", []):
            out.append({"key": f"nstodo:{t['note_id']}", "kind": "ns_todo", "title": t["title"], "detail": "Note Station to-do",
                        "date": t["created"], "due": t.get("due"), "people": [], "note_id": t["note_id"], "section_id": "",
                        "url": "", "waiting": False, "extra": {}})
        return out

    # ------------------------------------------------------------ carrying Focus over when to-dos move

    def carry_record(self) -> list[dict]:
        """The open to-dos in notes that Focus has done something with (state, seen, notes), by key with their note
        and text: taken before the notes move (e.g. from Note Station to the Notes tab), for carry_apply after."""
        known = set(self.focus.states(self.user)) | set(self.focus.seen(self.user)) | set(self.focus.note_counts(self.user))
        return [{"key": t["key"], "note_id": t["note_id"], "text": t["title"]}
                for t in self._todos(days=CARRY_DAYS) if t["kind"] == "todo" and t["key"] in known]

    def carry_apply(self, entries: list[dict], note_map: dict[str, str], dry_run: bool = False) -> dict:
        """Move what Focus knows about each recorded to-do to the same to-do in its new note. note_map: old note id
        -> new note id (as search knows them). Matched by note and text; failing that, by text alone when only one
        open to-do has it."""
        now = self._todos(days=CARRY_DAYS)
        by_note, by_text = {}, {}
        for t in now:
            if t["kind"] == "todo":
                by_note.setdefault((t["note_id"], t["title"]), []).append(t["key"])
                by_text.setdefault(t["title"], []).append(t["key"])
        moves, unmatched, used = {}, [], set()
        for e in entries:
            key, text = str(e.get("key") or ""), str(e.get("text") or "")
            if not key.startswith("todo:"):
                raise ValueError("each entry needs the key of a to-do (todo:...)")
            new_note = note_map.get(str(e.get("note_id") or ""))
            keys = [k for k in by_note.get((new_note, text), []) if k not in used] if new_note else []
            if not keys and len(by_text.get(text, [])) == 1 and by_text[text][0] not in used:
                keys = by_text[text]
            if not keys or keys[0] == key:
                if not keys:
                    unmatched.append({"key": key, "text": text[:120]})
                continue
            moves[key] = keys[0]
            used.add(keys[0])
        moved = {"state": 0, "seen": 0, "notes": 0} if dry_run else self.focus.move_keys(self.user, moves)
        return {"recorded": len(entries), "matched": len(moves), "moved": moved, "unmatched": unmatched,
                "dry_run": dry_run}

    def _review_activity(self) -> list[dict]:
        """PR review threads that need you (a reply, or checking a change), and other new comments on watched PRs."""
        if not self.reviews:
            return []
        threads = self.review_data.watched_threads(self.user)
        rows = self.review_data.unanswered_comments(self.user)
        out, tracked = [], set()
        for t in threads:
            tracked.add((t["review_id"], t["thread"]))
            if t["verdict"] not in ("reply", "check"):
                continue  # resolved, waiting on them, or not judged yet
            comments = json.loads(t["comments"] or "[]")
            last = next((c for c in reversed(comments) if not c["mine"]), None)
            where = f"{t['path']}{':' + str(t['line']) if t['line'] else ''}" if t["path"] else "the PR"
            when = (last or {}).get("created") or ""
            out.append({"key": f"review:{t['review_id']}:t:{t['thread']}:{t['last_activity']}", "kind": "review_reply",
                        "title": (f"{last['author']}: {last['body'][:140]}" if last else f"Thread on {where} changed")
                                 + ("" if t["verdict"] == "reply" else " (check the change)"),
                        "detail": f"{t['title']} · {where}",
                        "date": when[:10] or datetime.now().date().isoformat(), "due": None,
                        "people": [last["author"]] if last else [], "note_id": "", "section_id": "",
                        "url": t["pr_url"], "waiting": t["verdict"] == "reply",
                        "text": (last or {}).get("body", ""),
                        "extra": {"review_id": t["review_id"], "thread": t["thread"], "verdict": t["verdict"],
                                  "reason": t["reason"]}})
        for r in rows:
            data = json.loads(r["data"] or "{}")
            if (r["review_id"], str(data.get("thread_key") or data.get("thread") or "")) in tracked:
                continue  # part of one of your threads: covered above
            out.append({"key": f"review:{r['review_id']}:{r['event_id']}", "kind": "review_reply",
                        "title": f"{r['author']} {'replied to your review comment' if r['kind'] == 'reply' else 'commented'}: "
                                 f"{r['body'][:140]}",
                        "detail": r["title"], "date": datetime.fromtimestamp(r["created"]).date().isoformat(), "due": None,
                        "people": [r["author"]], "note_id": "", "section_id": "", "url": r["url"] or r["pr_url"],
                        "waiting": r["kind"] == "reply", "text": r["body"],
                        "extra": {"review_id": r["review_id"], "event_id": r["event_id"]}})
        return out

    # ------------------------------------------------------------ your own pull requests that need you

    def _my_prs(self) -> list[dict]:
        if not self.reviews:
            return []
        try:
            data = self.reviews.my_prs(max_age=600)  # Focus can show a PR a few minutes late; the My PRs page is live
        except Exception:
            log.exception("your pull requests are unavailable")
            return []
        out = []
        for pr in data["prs"]:
            if not pr["needs"]:
                continue
            when = (pr["activity"] or pr["created"] or "")[:10] or None
            out.append({"key": "mypr:" + hashlib.sha1(f"{pr['url']}|{pr['marker']}".encode()).hexdigest()[:16],
                        "kind": "my_pr", "title": pr["title"], "detail": f"your PR · {pr['repo']} #{pr['number']}",
                        "date": when, "due": None, "people": [n["who"] for n in pr["new"]], "note_id": "",
                        "section_id": "", "url": pr["url"],
                        "waiting": any(n["weight"] >= 15 for n in pr["needs"]),
                        "text": "\n".join(f"{n['who']}: {n['body']}" for n in pr["new"])[:1500],
                        "extra": {"needs": pr["needs"], "host": pr["host"], "number": pr["number"]}})
        return out

    # ------------------------------------------------------------ Azure DevOps tickets assigned to you

    CLOSED = {"closed", "done", "removed", "resolved", "completed", "cut", "won't fix", "wontfix", "rejected"}

    def _tickets(self) -> list[dict]:
        rows = self.items.of_kind(self.user, "work_item")
        out = []
        for r in rows:
            meta = json.loads(r["metadata"] or "{}")
            assigned = meta.get("assigned_to") or (re.search(r"Assigned to ([^<·]+?)\s*(?:·|<|$)", r["body"] or "") or [None, ""])[1]
            state = (meta.get("state") or "").strip()
            if not self.is_mine(assigned) or state.lower() in self.CLOSED:
                continue
            due = (meta.get("due") or "")[:10] or None
            out.append({"key": f"ticket:{r['item_id']}", "kind": "ticket", "title": r["title"],
                        "detail": " · ".join(x for x in (meta.get("type"), state, r["container"]) if x),
                        "date": datetime.fromtimestamp(r["occurred"], self.tz_or_none()).date().isoformat(), "due": due,
                        "people": [], "note_id": r["item_id"], "section_id": "", "url": r["url"], "waiting": False,
                        "text": "", "extra": {"item_id": r["item_id"], "priority": meta.get("priority"), "state": state,
                                              "type": meta.get("type") or ""}})
        return out

    def tz_or_none(self):
        return getattr(self, "tz", None)

    def _signals_fp(self) -> str:
        """What a message's facts depend on besides the message: your names, the watched reports, the rules."""
        watched = self.reports.watched() if self.reports else []
        return hashlib.sha1(json.dumps([SIGNAL_RULES, sorted(self.owners), sorted(self._names()), watched]).encode()
                            ).hexdigest()[:16]

    def _request_facts(self, r: dict) -> dict:
        """What one email or chat day says for Focus, from that item alone (stored, so it's worked out once):
        chat and day (a chat day's title is "<chat> (YYYY-MM-DD)"), mine (you wrote in it that day), group (a chat
        that gives Focus one item, its latest day: an alert channel, or a group chat's blockers), group_any (its latest
        day counts even when it holds nothing), item (the Focus candidate, or None)."""
        title = r["title"] or ""
        facts = {"chat": re.sub(r"\s*\(\d{4}-\d\d-\d\d\)$", "", title),
                 "day": (re.search(r"\((\d{4}-\d\d-\d\d)\)$", title) or [None, ""])[1],
                 "mine": False, "group": "", "group_any": False, "item": None}
        body = r["body"]
        if r["kind"] == "chat":
            facts["mine"] = any(re.search(rf"^\d\d:\d\d {re.escape(o)}:", body, re.M | re.I) for o in self.owners)
            if self.reports:
                body = self.reports.strip(body)  # automated reports are scored on their own (reports.py)
        day = datetime.fromtimestamp(r["occurred"]).date().isoformat()
        people = json.loads(r["people"] or "[]")
        if r["kind"] == "chat" and r["container"] == "Teams channel":
            # an alert channel: only alerts still firing, one item per channel (its latest day)
            name = facts["chat"]
            facts["group"], facts["group_any"] = name, True
            lines = body.splitlines()
            last_mine = max((i for i, l in enumerate(lines) if any(f" {o}:" in l.lower() for o in self.owners)),
                            default=-1)
            firing, names = active_alerts(lines[last_mine + 1:])
            if not firing:
                return facts
            who = (re.match(r"^\d\d:\d\d ([^:]+):", firing[-1]) or [None, ""])[1]
            title = ("Alert: " + "; ".join(names[:3]) + (f" (+{len(names) - 3} more)" if len(names) > 3 else "")
                     if names else r["title"])
            facts["item"] = {"key": f"item:{r['item_id']}", "kind": "chat",
                             "title": f"{title} · {name}" if names else title,
                             "detail": f"{name} · from {who}" if who else name, "text": chr(10).join(firing)[:3000],
                             "date": day, "due": None, "people": people, "note_id": "", "section_id": "",
                             "url": r["url"], "waiting": False,
                             "extra": {"sender": who, "item_id": r["item_id"], "tagged_by": "", "alert": "outage",
                                       "channel": name, "alerts": names}}
            return facts
        if r["kind"] == "email":
            sender = (re.search(r"^From:\s*(.+)$", body, re.M) or [None, ""])[1].strip()
            if sender.lower() in self.owners:
                return facts  # sent by you
            text = body.split("\n\n", 1)[-1]
            tagger = ""
        else:
            # Teams chat day: only what others wrote, after your last message
            lines = body.splitlines()
            last_mine = max((i for i, l in enumerate(lines)
                             if any(f" {o}:" in l.lower() for o in self.owners)), default=-1)
            others = [l for l in lines[last_mine + 1:] if not any(f" {o}:" in l.lower() for o in self.owners)]
            if not others:
                return facts
            text = "\n".join(others)
            sender = (re.match(r"^\d\d:\d\d ([^:]+):", others[-1]) or [None, ""])[1]
            named = self._named()
            tag_lines = [l for l in others if named and named.search(l.split(":", 2)[-1])]
            tagger = (re.match(r"^\d\d:\d\d ([^:]+):", tag_lines[-1]) or [None, ""])[1] if tag_lines else ""
            if len(people) > SMALL_CHAT:
                # a group chat: only messages that call you out are for you
                if not tag_lines:
                    outage = [l for l in others if OUTAGE_WORDS.search(l.split(":", 2)[-1])]
                    blockers = outage or [l for l in others if BLOCKER_WORDS.search(l.split(":", 2)[-1])]
                    asks = [] if blockers else [l for l in others if GROUP_ASK.search(l.split(":", 2)[-1])]
                    blockers = blockers or asks
                    if not blockers:
                        return facts
                    facts["group"] = facts["chat"]
                    who = (re.match(r"^\d\d:\d\d ([^:]+):", blockers[-1]) or [None, ""])[1]
                    facts["item"] = {"key": f"item:{r['item_id']}", "kind": "chat", "title": r["title"],
                                     "detail": f"From {who}" if who else r["container"],
                                     "text": chr(10).join(blockers)[:3000], "date": day, "due": None,
                                     "people": people, "note_id": "", "section_id": "", "url": r["url"],
                                     "waiting": False,
                                     "extra": {"sender": who, "item_id": r["item_id"], "tagged_by": "",
                                               "alert": "outage" if outage else "request" if asks else "blocker"}}
                    return facts
                text, sender = chr(10).join(tag_lines), tagger
            elif len(people) > 2 and last_mine < 0 and not tag_lines:
                return facts  # a small group chat you haven't joined in that day and nobody named you in
        tagged_by = tagger if r["kind"] == "chat" else ""
        if not REQUEST.search(text[:4000]) and not tagged_by:
            return facts  # neither a request nor a tag
        facts["item"] = {"key": f"item:{r['item_id']}", "kind": r["kind"], "title": r["title"],
                         "detail": f"{'From ' + sender if sender else r['container']}", "text": text[:3000],
                         "date": day, "due": None, "people": people, "note_id": "", "section_id": "", "url": r["url"],
                         "waiting": True, "extra": {"sender": sender, "item_id": r["item_id"], "tagged_by": tagged_by}}
        return facts

    def refresh_signals(self) -> list[tuple[dict, dict]]:
        """The recent emails and chat days, newest first, each with its facts: stored ones where the item and what it
        was read with are unchanged, worked out (and stored) for the rest. Run when items arrive, so the list doesn't
        have to."""
        days = int(self.settings_fn().get("priority_request_days", 7))
        since = time.time() - days * 86400
        heads = self.items.message_heads(self.user, ("email", "chat"), since, 400)
        fp = self._signals_fp()
        with self._signals_lock:
            stored = self.focus.signals(self.user, [h["item_id"] for h in heads])
            stale = [h["item_id"] for h in heads
                     if (s := stored.get(h["item_id"])) is None or s["hash"] != h["hash"] or s["fp"] != fp]
            if stale:
                fresh = []
                for r in self.items.messages(self.user, stale):
                    facts = self._request_facts(r)
                    stored[r["item_id"]] = {"hash": r["hash"], "fp": fp, "facts": facts}
                    fresh.append({"item_id": r["item_id"], "hash": r["hash"], "fp": fp, "occurred": r["occurred"],
                                  "facts": facts})
                self.focus.save_signals(self.user, fresh)
                self.focus.prune_signals(self.user, since - 30 * 86400)
        return [(h, stored[h["item_id"]]["facts"]) for h in heads if h["item_id"] in stored]

    def warm(self) -> None:
        """Work out what newly arrived messages say (requests, automated reports), so the list doesn't have to."""
        try:
            self.refresh_signals()
            if self.reports:
                self.reports.scan()
        except Exception:
            log.exception("working out Focus facts for new messages failed (the list will do it)")

    def _requests(self) -> list[dict]:
        """Requests waiting on you in recent emails and chats. Each message's facts are stored (refresh_signals);
        what depends on other messages is applied here: a chat day is answered once you've written there on a later
        day, and an alert channel or a group chat's blockers give one item, from their latest day."""
        rows = self.refresh_signals()
        mine_on: dict[str, set[str]] = {}
        for h, f in rows:
            if h["kind"] == "chat" and f["mine"]:
                mine_on.setdefault(f["chat"], set()).add(f["day"])
        group_seen, out = set(), []
        for h, f in rows:  # newest first
            if h["kind"] == "chat" and any(d > f["day"] for d in mine_on.get(f["chat"], ())):
                continue  # you've written in this chat since
            if f["group"]:
                if f["group"] in group_seen:
                    continue
                if f["group_any"] or f["item"]:
                    group_seen.add(f["group"])
            if f["item"]:
                out.append(f["item"])
        return out

    # ------------------------------------------------------------ scoring

    def _score(self, c: dict, s: dict, ai: dict | None) -> tuple[float, list[str], str | None]:
        alert = c["extra"].get("alert")
        if alert == "report":
            return c["extra"]["score"], list(c["extra"]["reasons"]), None
        if alert == "outage":
            # an outage reported in a group chat: needs your attention while it's fresh, even if nobody asked you
            age = (self.today() - date.fromisoformat(c["date"])).days if c.get("date") else 0
            who = c["extra"].get("sender") or "someone"
            if c["extra"].get("channel"):
                n = len(c["extra"].get("alerts") or []) or 1
                what = f"{n} alert{'s' if n > 1 else ''} firing" if c["extra"].get("alerts") else "alert"
                if age <= 1:
                    return 75.0, [f"{what} in the {c['extra']['channel']} channel"], None
                return 15.0, [f"{what} in the {c['extra']['channel']} channel, {age} days ago"], None
            if age <= 1:
                return 75.0, [f"outage reported by {who} in a group chat"], None
            return 15.0, [f"outage mentioned by {who} in a group chat, {age} days ago"], None
        if alert == "blocker":
            return 5.0, ["blocker mentioned in a group chat (not addressed to you)"], None
        if alert == "request":
            # e.g. "Hi all, could you review…": for the whole group, so it stays at the bottom
            return 8.0, [f"asked of the group, not you ({c['extra'].get('sender') or 'someone'})"], None
        today = self.today()
        reasons, score = [], 10.0
        written = date.fromisoformat(c["date"]) if c.get("date") else today
        text = c.get("text", "") if c["kind"] == "chat" else f"{c['title']}\n{c.get('text', '')}"  # a chat's name isn't a message
        due = date.fromisoformat(c["due"][:10]) if c.get("due") else due_from_text(text, written)
        if ai and ai.get("due"):
            try:
                due = min(filter(None, [due, date.fromisoformat(ai["due"][:10])]))
            except ValueError:
                pass
        if due:
            days = (due - today).days
            if days < 0:
                score += 40
                reasons.append(f"overdue {-days}d")
            elif days == 0:
                score += 35
                reasons.append("due today")
            elif days <= 2:
                score += 25
                reasons.append(f"due in {days}d")
            elif days <= 7:
                score += 12
                reasons.append(f"due {due:%a %b %d}")
        if ai:
            score += ai.get("urgency", 3) * 6 + ai.get("importance", 3) * 4 - 20
            # the ratings and their evidence, so a wrong call shows what to correct
            why = ai.get("reason") or ""
            if why and restates(why, c["title"]):
                why = ""  # a summary of the task says nothing about the ratings
            reasons.append(f"AI: urgency {ai.get('urgency', 3)}/5, importance {ai.get('importance', 3)}/5"
                           + (f". {why.rstrip('.')}" if why else ""))
        else:
            plain = PROCEDURAL.sub(" ", text).lower()
            words = [w for w in URGENT_WORDS + list(s.get("urgent_words") or []) if w and w.lower() in plain]
            if "as soon as possible" in words and "asap" in words:
                words.remove("as soon as possible")
            if prod_problem(text):
                words.append("production problem")
            if words:
                score += min(30, 15 + 5 * len(words))
                reasons.append("urgent wording: " + ", ".join(words[:3]))
        vips = [v for v in s.get("vip_people") or [] if v and (any(v.lower() in p.lower() for p in c["people"])
                                                                 or v.lower() in c.get("detail", "").lower()
                                                                 or v.lower() in text.lower())]
        if vips:
            score += 15
            reasons.append("involves " + ", ".join(vips[:2]))
        if c.get("waiting"):
            score += 15
            reasons.append("someone is waiting on you")
        if c["extra"].get("tagged_by"):
            score += 10
            reasons.append(f"{c['extra']['tagged_by']} tagged you")
        if c["extra"].get("verdict") == "reply":
            score += 10
            reasons.append(c["extra"].get("reason") or "needs your reply")
        elif c["extra"].get("verdict") == "check":
            reasons.append(c["extra"].get("reason") or "check their change")
        age = (today - written).days
        if c["kind"] == "my_pr":
            for n in c["extra"].get("needs", []):
                score += n["weight"] / 2
                reasons.append(n["text"])
        if c["kind"] == "ticket":
            score += 8
            reasons.append("assigned to you in Azure DevOps")
            prio = c["extra"].get("priority")
            if prio in (1, "1"):
                score += 20
                reasons.append("ADO priority 1")
            elif prio in (2, "2"):
                score += 10
                reasons.append("ADO priority 2")
            if (c["extra"].get("type") or "").lower() == "bug":
                score += 5
                reasons.append("bug")
            if c["extra"].get("state", "").lower() in ("blocked", "in review", "active", "in progress", "committed"):
                reasons.append(c["extra"]["state"].lower())
        if c["kind"] == "next_step":
            score += 10
            reasons.append("assigned to you in a meeting")
            if c["extra"].get("also_from") or c["extra"].get("same_as"):
                again = c["extra"].get("also_from") or []
                reasons.append(f"also in {', '.join(again[:2])}" if again else "said more than once")
        if c["kind"] in ("todo", "ns_todo", "next_step") and age > 0:
            score += min(15, age / 2)
            if age >= 7:
                reasons.append(f"open {age}d")
            if c["extra"].get("earlier_copies"):
                score += 5
                reasons.append("carried over")
        elif c["kind"] == "ticket" and age <= 1:
            score += 5
            reasons.append("updated " + ("today" if age == 0 else "yesterday"))
        elif c["kind"] in ("email", "chat") and age > 2:
            score -= min(15, age * 2)  # old messages fade unless something else marks them
        return max(0.0, min(100.0, score)), reasons, due.isoformat() if due else None

    # ------------------------------------------------------------ AI assessment (optional, cached)

    def _ai_cache(self, hashes: list[str]) -> dict[str, dict]:
        if not hashes:
            return {}
        return self.focus.ratings(self.user, hashes)

    @staticmethod
    def _hash(c: dict) -> str:
        return hashlib.sha1(f"{AI_VERSION}\n{c['title']}\n{c.get('text', '')}".encode()).hexdigest()[:20]

    def _assess(self, pending: list[dict]) -> None:
        """One batched call for items without a cached assessment; runs in the background."""
        if time.time() - self._ai_last < AI_EVERY or not self._ai_running.acquire(blocking=False):
            return
        self._ai_last = time.time()
        try:
            s = self.settings_fn()
            batch = pending[:25]
            listing = "\n".join(f"{i + 1}. [{c['kind']}] {c['title'][:200]} | {c.get('detail', '')[:120]} | written "
                                f"{c['date']} | {c.get('text', '')[:600]}" for i, c in enumerate(batch))
            prompt = (f"Today is {self.today().isoformat()}. Items:\n{listing}\n\nReturn JSON: {{\"items\": [{{\"n\": "
                      f"<item number>, \"urgency\": 1-5, \"importance\": 1-5, \"due\": \"YYYY-MM-DD or null\", "
                      f"\"reason\": \"why these ratings: the evidence (deadline, who is waiting, impact), not the task "
                      f"restated\"}}]}}")
            r = httpx.post(f"{self.enricher_url}/llm/generate", headers=self._enricher_headers(),
                           json={"endpoint": s.get("review_endpoint", "cloud"), "model": s.get("planner_model", ""),
                                 "prompt": prompt, "system": AI_SYSTEM, "max_tokens": 3000, "purpose": "priority",
                                 "json": True}, timeout=180, trust_env=False)
            if r.status_code >= 400:
                log.warning("priority assessment unavailable: %s", r.text[:200])
                return
            items = []
            for obj in _objects(r.json()["text"]):  # one {"items": [...]}, or one object per item, or both
                if isinstance(obj.get("items"), list):
                    items += [x for x in obj["items"] if isinstance(x, dict)]
                elif "n" in obj:
                    items.append(obj)
            if not items:
                log.warning("priority assessment: no ratings in the reply")
            now, rated = time.time(), {}
            for it in items:
                n = it.get("n")
                if not isinstance(n, int) or not 1 <= n <= len(batch):
                    continue
                rated[self._hash(batch[n - 1])] = {
                    "urgency": min(5, max(1, int(it.get("urgency") or 3))),
                    "importance": min(5, max(1, int(it.get("importance") or 3))),
                    "due": it.get("due") if isinstance(it.get("due"), str) and re.match(r"\d{4}-\d\d-\d\d", it.get("due") or "") else None,
                    "reason": str(it.get("reason") or "")[:160]}
            self.focus.save_ratings(self.user, rated, now)
        except Exception:
            log.exception("priority assessment failed")
        finally:
            self._ai_running.release()

    # ------------------------------------------------------------ context for a chat or email (Focus preview)

    def _names(self) -> set[str]:
        return set(self.my_names()) | self.owners

    def _named(self):
        """A pattern for your names as whole words (None when no names are set)."""
        names = sorted(self._names(), key=len, reverse=True)
        return re.compile(r"(?<![\w])(" + "|".join(re.escape(n) for n in names) + r")(?![\w])", re.I) if names else None

    def _message(self, key: str):
        if not key.startswith("item:"):
            raise KeyError(key)
        # item:<id>, or item:<id>#HH:MM for one message of a chat day (an automated report)
        r = self.items.get(self.user, key[5:].split("#")[0])
        if not r or r["kind"] not in ("chat", "email"):
            raise KeyError(key)
        body = r["body"]
        if r["format"] == "html":
            body = html.unescape(re.sub(r"<[^>]+>", " ", body))
        return r, body

    def _chat_lines(self, body: str) -> list[dict]:
        """A chat day as messages: time, who, text, whether it's yours, and whether it came after your last one."""
        names, lines = self._names(), []
        for raw in body.splitlines():
            m = CHAT_LINE.match(raw)
            if m:
                who = m.group(2).strip()
                lines.append({"time": m.group(1), "who": who, "text": m.group(3), "mine": who.lower() in names})
            elif lines and raw.strip():
                lines[-1]["text"] += "\n" + raw  # a message over several lines
        last_mine = max((i for i, l in enumerate(lines) if l["mine"]), default=-1)
        named = self._named()
        for i, l in enumerate(lines):
            l["waiting"] = i > last_mine and not l["mine"]
            l["tagged"] = bool(named and not l["mine"] and named.search(l["text"]))  # someone else names you
        return lines

    def context(self, key: str) -> dict:
        r, body = self._message(key)
        out = {"key": key, "kind": r["kind"], "title": r["title"], "url": r["url"], "container": r["container"],
               "people": json.loads(r["people"] or "[]"), "occurred": r["occurred"]}
        if r["kind"] == "chat":
            lines = self._chat_lines(body)
            out["earlier"] = max(0, len(lines) - CONTEXT_LINES)
            out["lines"] = lines[-CONTEXT_LINES:]
        else:
            head, _, text = body.partition("\n\n")
            out["headers"] = head[:1500]
            out["text"] = text[:8000]
        cached = self._summary_cache(body)
        out["summary"] = cached
        if "#" in key and self.reports:
            out["report"] = self.reports.detail(key)
            out["report_time"] = key.rsplit("#", 1)[1]
            if out["report"] and out["report"].get("summary"):
                out["summary"] = {"summary": out["report"]["summary"], "ask": None, "due": None}
        return out

    def _summary_cache(self, body: str) -> dict | None:
        h = hashlib.sha1(body.encode()).hexdigest()[:20]
        return self.focus.summary(self.user, h)

    def summarize(self, key: str) -> dict:
        """What the chat or email asks of you, in a sentence or two (cached; uses the planner model, metered)."""
        r, body = self._message(key)
        if "#" in key and self.reports:
            d = self.reports.detail(key) or {}
            return {"summary": d.get("summary") or "This report hasn't been read yet.", "ask": None, "due": None}
        cached = self._summary_cache(body)
        if cached:
            return cached
        if not self.settings_fn().get("priority_summary", True):
            raise RuntimeError("summaries are turned off (Settings › AI models)")
        if r["kind"] == "chat":
            lines = self._chat_lines(body)[-CONTEXT_LINES:]
            text = "\n".join(f"{l['time']} {l['who']}{' (me)' if l['mine'] else ''}: {l['text']}" for l in lines)
        else:
            text = body[:6000]
        me = ", ".join(sorted(self._names())) or "the user"
        prompt = (f"I am {me}. Today is {self.today().isoformat()}. This {r['kind']} is titled \"{r['title']}\".\n\n"
                  f"{text}\n\nReturn JSON: {{\"summary\": \"one or two sentences: what is going on and what they "
                  f"want from me\", \"ask\": \"the specific thing I'm asked to do, or null\", \"due\": "
                  f"\"YYYY-MM-DD or null\"}}")
        s = self.settings_fn()
        resp = httpx.post(f"{self.enricher_url}/llm/generate", headers=self._enricher_headers(),
                          json={"endpoint": s.get("review_endpoint", "cloud"), "model": s.get("planner_model", ""),
                                "prompt": prompt, "system": SUMMARY_SYSTEM, "max_tokens": 400,
                                "purpose": "priority", "json": True}, timeout=120, trust_env=False)
        if resp.status_code >= 400:
            try:
                reason = resp.json().get("error") or resp.text
            except ValueError:
                reason = resp.text
            raise RuntimeError(f"summary unavailable: {reason[:200]}")
        raw = resp.json()["text"]
        m = re.search(r"\{.*\}", raw, re.S)
        try:
            got = json.loads(m.group(0) if m else raw)
        except ValueError:
            got = {"summary": raw.strip()[:600]}
        res = {"summary": str(got.get("summary") or "")[:600],
               "ask": str(got["ask"])[:300] if got.get("ask") not in (None, "", "null") else None,
               "due": got.get("due") if isinstance(got.get("due"), str) and re.match(r"\d{4}-\d\d-\d\d", got.get("due") or "") else None}
        self.focus.save_summary(self.user, hashlib.sha1(body.encode()).hexdigest()[:20], res, time.time())
        return res

    # ------------------------------------------------------------ the list

    def _states(self) -> dict[str, dict]:
        return self.focus.states(self.user)

    def list(self, show: str = "open", bands: set[str] | None = None, days: int | None = None,
             kinds: set[str] | None = None, limit: int | None = None) -> dict:
        """The ranked list. Filters (open items only): bands (P1..P4), days (written in the last N days), kinds (todo,
        next_step, message, review), limit. Pinned items and items due within a week are always kept."""
        s = self.settings_fn()
        candidates = (self._todos() + self._steps() + self._review_activity() + self._requests() + self._tickets()
                      + self._my_prs())
        if self.reports:
            try:
                candidates += self.reports.candidates(int(s.get("priority_request_days", 7)))
            except Exception:
                log.exception("automated reports unavailable")
        use_ai = bool(s.get("priority_ai"))
        cache = self._ai_cache([self._hash(c) for c in candidates]) if use_ai else {}
        if use_ai:
            pending = [c for c in candidates if self._hash(c) not in cache and c["kind"] != "report"]
            if pending:
                threading.Thread(target=self._assess, args=(pending,), daemon=True).start()
        states, now = self._states(), time.time()
        out = []
        for c in candidates:
            score, reasons, due = self._score(c, s, cache.get(self._hash(c)))
            st = states.get(c["key"], {})
            if not st.get("done"):  # a duplicate next step you marked done counts for the merged item
                st = next((states[k] for k in c["extra"].get("same_as", []) if states.get(k, {}).get("done")
                           and states[k].get("closed_as") != "duplicate"), st)
            effective = st.get("override_score")
            if effective is None and st.get("band"):
                effective = BAND_SCORE[st["band"]]
            if effective is None:
                effective = score
            snoozed = bool(st.get("snoozed_until") and st["snoozed_until"] > now)
            status = "done" if st.get("done") else "snoozed" if snoozed else "open"
            if (show == "open" and status != "open") or (show in ("done", "snoozed") and status != show):
                continue
            item = {k: c[k] for k in ("key", "kind", "title", "detail", "date", "people", "note_id", "section_id",
                                      "url", "extra")}
            item.update(score=round(score, 1), effective=round(effective, 1), band=st.get("band") or band(effective),
                        reasons=reasons, due=due, pinned=bool(st.get("pinned")), status=status,
                        snoozed_until=st.get("snoozed_until"), note=st.get("note", ""),
                        closed_as=st.get("closed_as") or "" if status == "done" else "",
                        manual=st.get("override_score") is not None or bool(st.get("band")))
            out.append(item)
        counts = self._note_counts()
        seen = self._seen()
        for i in out:
            i["first_seen"] = seen.get(i["key"])
            n = counts.get(i["key"])
            i["notes"] = {"count": n[0], "last": n[1], "last_at": n[2]} if n else None
        out.sort(key=lambda i: (not i["pinned"], -i["effective"], i["date"] or ""))
        total = len(out)
        if show == "open" and (bands or days or kinds):
            cutoff = (self.today() - timedelta(days=days)).isoformat() if days else ""
            soon = (self.today() + timedelta(days=7)).isoformat()
            group = {"todo": "todo", "ns_todo": "todo", "next_step": "next_step", "email": "message", "chat": "message", "report": "message",
                     "review_reply": "review", "my_pr": "review", "ticket": "ticket"}

            def keep(i):
                if i["pinned"] or (i.get("due") and i["due"] <= soon):
                    return True
                return ((not bands or i["band"] in bands) and (not days or i["kind"] == "ticket" or (i["date"] or "") >= cutoff)
                        and (not kinds or group.get(i["kind"], "todo") in kinds))
            out = [i for i in out if keep(i)]
        matching = len(out)
        if limit and show == "open":
            out = out[:limit]
        if show == "done":
            out += [{"key": k, "kind": "done", "title": st["title"], "status": "done", "done_at": st["done_at"],
                     "closed_as": st.get("closed_as") or "",
                     "notes": ({"count": counts[k][0], "last": counts[k][1], "last_at": counts[k][2]} if k in counts else None)}
                    for k, st in states.items() if st.get("done") and k not in {i["key"] for i in out}][:50]
        return {"items": out, "ai": use_ai, "generated": now, "total": total, "matching": matching}

    # ------------------------------------------------------------ new items: first seen, and announced

    def _seen(self) -> dict[str, float]:
        return self.focus.seen(self.user)

    def check_new(self, notify=None) -> list[dict]:
        """Record items that appeared since the last check; announce the new ones in the chosen bands (notify(items)).
        The first check only records what's there, so a fresh start doesn't announce everything."""
        items = [i for i in self.list("open")["items"] if i["status"] == "open"]
        now = time.time()
        known = self.focus.seen(self.user)
        first_run = not known
        fresh = [i for i in items if i["key"] not in known]
        self.focus.add_seen(self.user, [(i["key"], i["band"]) for i in fresh], now, now if first_run else None)
        if first_run:
            return []
        if fresh:
            self.on_change("focus")
        bands = set(self.settings_fn().get("focus_notify") or [])
        news = [i for i in fresh if i["band"] in bands]
        still = {i["key"] for i in items}  # an alert that couldn't be sent goes with the next check, while it matters
        due = [i for i in getattr(self, "_unsent", []) if i["key"] in still] + news
        if due and notify:
            try:
                notify(due)
                self.focus.mark_notified(self.user, [i["key"] for i in due], now)
                self._unsent = []
            except Exception as e:
                self._unsent = due[-50:]
                log.warning("a Focus alert could not be sent (%s); trying again at the next check", type(e).__name__)
        return news

    def on_change(self, topic: str) -> None:
        """Told when new items appear in this person's Focus (the hub sends it to their open pages)."""

    def new_since(self, since: float) -> list[dict]:
        return self.focus.seen_since(self.user, since, 100)

    # ------------------------------------------------------------ action notes

    def _note_counts(self) -> dict[str, tuple[int, str, float]]:
        """key -> (number of notes, the latest note's text, when)."""
        return self.focus.note_counts(self.user)

    def add_note(self, key: str, text: str, title: str = "") -> dict:
        text = (text or "").strip()
        if not key or not isinstance(key, str) or len(key) > 300:
            raise ValueError("key is required")
        if not text:
            raise ValueError("write what was done")
        if len(text) > 4000:
            raise ValueError("a note can be at most 4,000 characters")
        now = time.time()
        note_id = self.focus.add_note(self.user, key, (title or "")[:300], text, now)
        self.db._changed()  # notes are in the search snapshot
        return {"id": note_id, "key": key, "title": (title or "")[:300], "text": text, "created": now}

    def notes(self, key: str = "", q: str = "", limit: int = 100, offset: int = 0) -> dict:
        """Action notes, newest first: one item's (key), or all, optionally matching words in the note or the title."""
        rows, total = self.focus.notes(self.user, key, (q or "").split()[:8], max(1, min(limit, 500)), max(0, offset))
        return {"notes": rows, "total": total}

    def delete_note(self, note_id: int) -> None:
        if not self.focus.delete_note(self.user, note_id):
            raise KeyError(note_id)
        self.db._changed()

    def set_state(self, key: str, changes: dict, title: str = "") -> None:
        allowed = {"override_score", "band", "pinned", "snoozed_until", "done", "duplicate", "note"}
        if not key or not isinstance(key, str) or len(key) > 300:
            raise ValueError("key is required")
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
        if "band" in changes and changes["band"] not in (None, "P1", "P2", "P3", "P4"):
            raise ValueError("band must be P1, P2, P3, P4 or empty")
        if changes.get("band"):
            changes["override_score"] = None  # a chosen priority replaces an earlier manual position
        fields = dict(changes)
        if "duplicate" in fields:  # closed as a duplicate: it leaves Focus like done, but nothing was done
            if fields.pop("duplicate"):
                fields["done"], fields["closed_as"] = True, "duplicate"
            elif "done" not in fields:
                fields["done"] = False
        for f in ("pinned", "done"):
            if f in fields:
                fields[f] = int(bool(fields[f]))
        if "done" in fields:
            fields.setdefault("closed_as", "")
        if fields.get("done"):
            fields["done_at"] = time.time()
        fields["updated"] = time.time()
        if title:
            fields["title"] = title[:300]
        self.focus.set_state(self.user, key, fields, time.time())

    def reorder(self, key: str, above: str | None, below: str | None) -> float:
        """Place key between two neighbours (by their current scores). Returns its new score."""
        items = {i["key"]: i for i in self.list("open")["items"]}
        hi = items[above]["effective"] if above in items else None
        lo = items[below]["effective"] if below in items else None
        if hi is None and lo is None:
            raise ValueError("give the item above or below the new position")
        new = (hi + lo) / 2 if hi is not None and lo is not None else (hi - 1 if hi is not None else lo + 1)
        new = max(0.0, min(100.0, new))
        self.set_state(key, {"override_score": new, "band": None}, title=items.get(key, {}).get("title", ""))
        return new


def notes_for_snapshot(db, user: int) -> list[dict]:
    """A person's Focus notes (what they did about an item), for the search snapshot. Notes are never edited, only
    deleted, so a note's id and time identify its text."""
    return db.repo("focus").all_notes(user)
