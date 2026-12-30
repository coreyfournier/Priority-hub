"""The MCP tools over the hub's other pages: my_metrics, day_summary, pr_reviews, get_review, focus_item,
update_focus_item, add_focus_note, list_documents, read_document, ask_history and read_ask.

The hub is the real app; the services behind it are stand-ins that answer in the shapes the real ones do, so this
checks the calls, the hub's rule for Focus changes from Claude ("mcp_focus_actions", off by default, limited per
hour, in the change log) and what the tools say.
"""
import os
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

ROOT = Path(tempfile.mkdtemp())
for n in ("notes", "data", "published", "local", "hub-pub", "enrich"):
    (ROOT / n).mkdir(parents=True)
os.environ.update(NOTES_DIR=str(ROOT / "notes"), DATA_DIR=str(ROOT / "data"), PUBLISHED_DIR=str(ROOT / "published"),
                  LOCAL_DIR=str(ROOT / "local"), HUB_DIR=str(ROOT / "hub-pub"), ENRICH_DIR=str(ROOT / "enrich"),
                  OWNER_NAMES="Jordan Lee", TZ="UTC", MCP_TOKEN="m" * 40, ADMIN_TOKEN="a" * 40,
                  NOTE_STATION_USERS="", HUB_URL="http://hub.test")

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from notesearch import server  # noqa: E402
from notesearch.hub import app as hub_app  # noqa: E402
from notesearch.hub.app import Publisher, build_app  # noqa: E402
from notesearch.hub.notes import NoteStore  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402

ADMIN = "a" * 40
TODAY = datetime.now(ZoneInfo("UTC")).date()


def ok(cond, what):
    if not cond:
        print("FAILED:", what)
        sys.exit(1)
    print("ok:", what)


def fails(fn, *args, words="", **kw):
    try:
        fn(*args, **kw)
    except ToolError as e:
        return words in str(e)
    return False


# ------------------------------------------------------------------ stand-ins for the hub's services

class Metrics:
    asked = []

    def settings(self):
        return {"work_start": "09:00", "work_end": "17:00"}

    def day_summary(self, day):
        Metrics.asked.append(day)
        return {"day": day, "workday": True, "work": {"start": "09:00", "end": "17:00"},
                "minutes": {"meetings": 150, "chats": 40, "prs": 25, "total": 200, "outside_hours": 15,
                            "during_meetings": 10, "longest_free": 95},
                "counts": {"meetings": 3, "conversations_yours": 4, "replies": 12, "prs_reviewed": 2,
                           "pr_comments": 5, "prs_opened": 0},
                "blocks": [{"kind": "meeting", "title": "Platform sync", "start": "09:30", "end": "10:30",
                            "minutes": 60, "basis": "calendar"},
                           {"kind": "pr", "title": "Retry the export", "start": "11:00", "end": "11:25",
                            "minutes": 25, "basis": "estimated", "item_id": "x"}]}

    def week(self, day):
        first = date.fromisoformat(day) - timedelta(days=date.fromisoformat(day).weekday())
        days = [self.day_summary((first + timedelta(days=i)).isoformat()) for i in range(3)]
        days += [{"day": (first + timedelta(days=i)).isoformat(), "future": True} for i in range(3, 7)]
        return {"start": first.isoformat(), "end": (first + timedelta(days=6)).isoformat(), "settings": {},
                "days": days, "minutes": {"meetings": 450, "chats": 120, "prs": 75, "total": 600,
                                          "outside_hours": 45, "during_meetings": 30},
                "counts": {"meetings": 9, "replies": 36},
                "top": [{"kind": "meeting", "title": "Platform sync", "minutes": 180}]}


class Day:
    def build(self, day):
        date.fromisoformat(day)
        return {"day": day, "weekday": "Wednesday", "day_notes": "Focus on the ledger export.",
                "counts": {"events": 1, "recordings": 1, "chats": 1, "emails": 1},
                "timeline": [
                    {"type": "event", "time": "09:30", "title": "Platform sync", "response": "accepted",
                     "people": ["Sam Rivera", "Priya Shah"], "notes": "- agreed to ship behind a flag",
                     "recordings": [{"title": "Platform sync (Zoom)", "next_steps": [
                         {"text": "Write the rollout plan", "owner": "Jordan Lee", "due": "2026-12-15"}]}],
                     "linked": [{"type": "chat", "title": "Export questions"}]},
                    {"type": "recording", "time": "13:00", "title": "Design review", "people": [], "notes": "",
                     "recordings": [{"title": "Design review (Teams)", "next_steps": [
                         {"text": "Share the diagram", "owner": "Sam Rivera", "due": None}]}], "linked": []},
                    {"type": "email", "time": "11:02", "title": "Quarterly numbers", "detail": "Robin Park"},
                    {"type": "done", "time": "15:10", "title": "Reply to the vendor"}],
                "written": [{"title": "Daily 12/9/26", "note_id": "hub:n_20261209_a1b2c3", "detail": "Daily Notes"}]}


class Digests:
    def list(self, day):
        return [{"id": "d2", "status": "running"},
                {"id": "d1", "status": "done", "upto": "16:00",
                 "result": {"headline": "The export is close; one blocker left.",
                            "topics": [{"title": "Export", "summary": "Sam found a timeout in staging.",
                                        "status": "blocked", "for_me": ["Approve the config change"],
                                        "decisions": ["Ship Monday"], "open": [], "chats": ["C1"]}]}}]


FOCUS = [{"key": "item:chat-1", "kind": "chat", "title": "Can you check the export numbers?", "detail": "Priya Shah",
          "date": "2026-12-09", "people": ["Priya Shah"], "note_id": "", "section_id": "", "url": "", "extra": {},
          "band": "P2", "pinned": False, "status": "open", "reasons": ["asked you directly"], "due": None},
         {"key": "todo:abc", "kind": "todo", "title": "Send the retry design", "detail": "Daily 12/8/26",
          "date": "2026-12-08", "people": [], "note_id": "hub:n_20261208_zzzzzz", "section_id": "s1", "url": "",
          "extra": {}, "band": "P3", "pinned": False, "status": "open", "reasons": [], "due": "2026-12-12"}]


class Priorities:
    states, notes_added = [], []

    def list(self, show, bands=None, days=None, kinds=None, limit=None):
        return {"items": FOCUS if show == "all" else FOCUS[:1]}

    def my_names(self):
        return ["Jordan Lee"]

    def context(self, key):
        if key != "item:chat-1":
            raise KeyError(key)
        return {"key": key, "kind": "chat", "earlier": 3,
                "lines": [{"time": "10:01", "who": "Priya Shah", "text": "Can you check the export numbers?", "mine": False},
                          {"time": "10:05", "who": "Jordan Lee", "text": "Looking now", "mine": True}],
                "summary": {"summary": "Priya wants the export numbers checked.", "ask": "check the numbers", "due": None}}

    def notes(self, key="", q="", limit=100, offset=0):
        rows = [n for n in Priorities.notes_added if n["key"] == key]
        return {"notes": rows, "total": len(rows)}

    def add_note(self, key, text, title=""):
        n = {"id": len(Priorities.notes_added) + 1, "key": key, "title": title, "text": text, "created": 1765300000}
        Priorities.notes_added.append(n)
        return n

    def set_state(self, key, changes, title=""):
        Priorities.states.append((key, changes, title))


class Reviews:
    def list(self, limit):
        return [{"id": "r1", "pr_url": "https://github.com/example/ledger/pull/42", "title": "Retry the export",
                 "status": "done", "step": "", "error": "", "created": 1765300000, "pr_state": "open", "unread": 2}]

    def review_requests(self, refresh=False):
        return {"prs": [{"repo": "example/ledger", "number": 43, "title": "Add the audit table", "author": "srivera",
                         "url": "https://github.com/example/ledger/pull/43", "draft": False, "review_id": "",
                         "tagged": {"by": "Sam Rivera", "chat": "Ledger team"}}],
                "problems": ["ado: token expired"]}

    def my_prs(self, refresh=False):
        return {"prs": [{"repo": "example/ledger", "number": 40, "title": "Faster export",
                         "url": "https://github.com/example/ledger/pull/40",
                         "needs": [{"text": "Priya Shah requested changes", "weight": 20}]}], "problems": []}

    def get(self, review_id):
        if review_id != "r1":
            raise hub_app.ReviewError("no such review")
        return {"id": "r1", "pr_url": "https://github.com/example/ledger/pull/42", "title": "Retry the export",
                "status": "done", "created": 1765300000, "events": [], "threads": [{"status": "open"}],
                "result": {"summary": "Adds retries to the export.", "risk": "medium", "overall_comment": "",
                           "findings": [{"id": "f1", "file": "src/export.py", "line": 88, "severity": "major",
                                         "title": "No backoff", "comment": "Retries hammer the API.",
                                         "rationale": "Rule 3 asks for backoff.", "already_raised_by": None}]}}


class Documents:
    def list(self, q="", limit=50, offset=0):
        rows = [{"id": "doc1", "title": "Export rollout plan", "summary": "Steps to ship the export", "ask_id": "a1",
                 "version": 2, "created": 1765300000, "updated": 1765310000, "size": 120}]
        rows = [r for r in rows if all(w.lower() in (r["title"] + r["summary"]).lower() for w in q.split())]
        return {"documents": rows, "total": len(rows)}

    def get(self, doc_id, version=None):
        if doc_id != "doc1":
            raise ValueError("no such document")
        return {"id": "doc1", "title": "Export rollout plan", "summary": "Steps to ship the export", "ask_id": "a1",
                "version": 2, "created": 1765300000, "updated": 1765310000, "shown_version": version or 2,
                "body": "# Plan\n\n1. Flag on in staging\n" + ("x" * 70000), "tables": 0, "versions": []}


class Ask:
    documents = Documents()

    def history(self, limit=40, review_id="", scope="", q="", offset=0, with_total=False):
        rows = [{"id": "a2", "parent_id": "a1", "question": "And the rollback?", "status": "done",
                 "created": 1765300000, "preview": "Turn the flag off."}]
        return (rows, 1) if with_total else rows

    def modes(self):
        return {}

    def local_model(self):
        return None

    def thread(self, ask_id):
        if ask_id != "a2":
            raise ValueError("no such question")
        return [{"id": "a1", "question": "How do we ship the export?", "answer": "Behind a flag.", "created": 1765290000,
                 "status": "done", "parent_id": ""},
                {"id": "a2", "question": "And the rollback?", "answer": "Turn the flag off.", "created": 1765300000,
                 "status": "done", "parent_id": "a1"}]


db = HubDB(ROOT / "hub" / "hub.db")
store = NoteStore(ROOT / "hub-notes", ZoneInfo("UTC"))
pub = Publisher(db, store, ROOT / "hub-pub")
services = SimpleNamespace(notes=store, reviews=Reviews(), priorities=Priorities(), ask=Ask(), day=Day(),
                           documents=Ask.documents, metrics=Metrics(), digests=Digests())
hub = build_app(db, store, pub, ADMIN, "i" * 40, for_user=lambda user: services)
client = TestClient(hub)
me = {"Authorization": f"Bearer {ADMIN}", "X-User-Id": "1"}


class Hub:
    def __init__(self, url):
        assert url == "http://hub.test", url

    def __enter__(self):
        return client

    def __exit__(self, *exc):
        return False


server._hub_client = Hub

# ------------------------------------------------------------------ my metrics and the day

out = server.my_metrics()
ok(Metrics.asked[-1] == TODAY.isoformat(), "my_metrics: today by default")
ok("Total 3h 20m: meetings 2h 30m, chats 40m, PRs 25m" in out and "longest free stretch 1h 35m" in out
   and "3 meetings" in out and "09:30-10:30 meeting: Platform sync (1h 00m)" in out and "(25m, estimated)" in out,
   f"my_metrics day: totals, counts and blocks\n{out}")
out = server.my_metrics("week", "2026-12-09")
ok(out.startswith("Week 2026-12-07 to 2026-12-13") and "Total 10h 00m" in out and out.count("\n- 2026-12-") == 3
   and "meeting: Platform sync (3h 00m)" in out, f"my_metrics week: days so far and where the time went\n{out}")
ok(fails(server.my_metrics, "month", words="day"), "my_metrics: only day or week")
ok(fails(server.my_metrics, "day", "12/9/2026", words="YYYY-MM-DD"), "my_metrics: a bad date")

out = server.day_summary("2026-12-09")
ok(out.startswith("# Wednesday 2026-12-09") and "Focus on the ledger export." in out
   and "09:30 meeting: Platform sync (accepted) | Sam Rivera, Priya Shah" in out
   and "next step: Write the rollout plan (owner Jordan Lee) due 2026-12-15" in out
   and "linked chat: Export questions" in out and "11:02 email: Quarterly numbers | Robin Park" in out
   and "15:10 done: Reply to the vendor" in out and "note_id: hub:n_20261209_a1b2c3" in out
   and "13:00 recorded meeting: Design review" in out and "next step: Share the diagram (owner Sam Rivera)" in out
   and "The export is close" in out and "Export [blocked]: Sam found a timeout" in out
   and "for the user: Approve the config change" in out and "decided: Ship Monday" in out,
   f"day_summary: meetings, entries, notes and the chat summary\n{out}")

# ------------------------------------------------------------------ PRs and reviews

out = server.pr_reviews()
ok("Add the audit table (example/ledger#43) by srivera" in out and "tagged by Sam Rivera in Ledger team" in out
   and "(could not check ado: token expired)" in out, f"pr_reviews waiting\n{out}")
out = server.pr_reviews("mine")
ok("Faster export (example/ledger#40) | needs: Priya Shah requested changes" in out, f"pr_reviews mine\n{out}")
out = server.pr_reviews("reviews")
ok("Retry the export | done | PR open | 2 new on the PR" in out and "review_id: r1" in out, f"pr_reviews reviews\n{out}")
ok(fails(server.pr_reviews, "all", words="waiting"), "pr_reviews: a bad choice")
out = server.get_review("r1")
ok("Risk: medium" in out and "[major] No backoff (src/export.py:88)" in out and "why: Rule 3" in out
   and "1 open comment thread" in out, f"get_review\n{out}")
ok(fails(server.get_review, "nope", words="no such review"), "get_review: an unknown review")

# ------------------------------------------------------------------ Focus

out = server.whats_next()
ok("key: item:chat-1" in out, "whats_next shows each item's key")
out = server.focus_item("item:chat-1")
ok("Why: asked you directly" in out and "Summary: Priya wants the export numbers checked." in out
   and "(3 earlier not shown)" in out and "10:05 Jordan Lee (the user): Looking now" in out, f"focus_item: a chat\n{out}")
out = server.focus_item("todo:abc")
ok("note_id hub:n_20261208_zzzzzz" in out and "due 2026-12-12" in out, f"focus_item: a to-do points to its note\n{out}")
ok(fails(server.focus_item, "item:nope", words="whats_next"), "focus_item: an unknown key")

ok(fails(server.update_focus_item, "item:chat-1", "done", words="turned off"), "off by default: Claude can't change Focus")
ok(fails(server.add_focus_note, "item:chat-1", "replied", words="turned off") and not Priorities.notes_added,
   "nor add notes")
r = client.post("/priorities/state", headers=me, json={"key": "item:chat-1", "changes": {"pinned": True}})
ok(r.status_code == 200, "you still can")
ok(client.patch("/admin/settings", headers=me, json={"mcp_focus_actions": 1}).status_code == 400,
   "the setting is true or false")
ok(client.patch("/admin/settings", headers=me, json={"mcp_focus_actions": True}).status_code == 200, "turned on")
Priorities.states.clear()

out = server.update_focus_item("item:chat-1", "done")
ok(Priorities.states[-1] == ("item:chat-1", {"done": True}, "Can you check the export numbers?")
   and out.startswith("Marked done"), f"done, with the item's title {out}")
until = (TODAY + timedelta(days=3)).isoformat()
server.update_focus_item("todo:abc", "snooze", until=until)
want = datetime.combine(TODAY + timedelta(days=3), datetime.min.time(), ZoneInfo("UTC")).timestamp() + 8 * 3600
ok(Priorities.states[-1][1] == {"snoozed_until": want}, "snooze: back at 08:00 that day")
ok(fails(server.update_focus_item, "todo:abc", "snooze", until=TODAY.isoformat(), words="after today"),
   "snooze: only to a later day")
ok(fails(server.update_focus_item, "todo:abc", "snooze", words="YYYY-MM-DD"), "snooze needs a day")
server.update_focus_item("todo:abc", "priority", priority="p1")
ok(Priorities.states[-1][1] == {"band": "P1"}, "priority P1")
server.update_focus_item("todo:abc", "priority", priority="auto")
ok(Priorities.states[-1][1] == {"band": None, "override_score": None}, "priority back to automatic")
server.update_focus_item("todo:abc", "pin")
ok(Priorities.states[-1][1] == {"pinned": True}, "pin")
ok(fails(server.update_focus_item, "todo:abc", "priority", priority="urgent", words="P1"), "a bad priority")
ok(fails(server.update_focus_item, "todo:abc", "delete", words="action must be"), "an unknown action")
n = len(Priorities.states)
ok(fails(server.update_focus_item, "item:nope", "done", words="whats_next") and len(Priorities.states) == n,
   "an unknown key changes nothing")
out = server.add_focus_note("item:chat-1", "Replied with the numbers")
ok(Priorities.notes_added[-1]["text"] == "Replied with the numbers" and out.startswith("Noted on"), "add_focus_note")
ok("Replied with the numbers" in server.focus_item("item:chat-1"), "focus_item shows the note")
actions = [e["action"] for e in client.get("/changes", headers=me).json()["changes"]]
ok("focus.state" in actions and "focus.note" in actions, f"Claude's Focus changes are in the change log {actions}")

client.patch("/admin/settings", headers=me, json={"mcp_writes_per_hour": 0})  # no more for now
ok(fails(server.update_focus_item, "todo:abc", "unpin", words="last hour"), "Focus changes are limited per hour")
client.patch("/admin/settings", headers=me, json={"mcp_writes_per_hour": 60})

# ------------------------------------------------------------------ documents and Ask

out = server.list_documents()
ok("Export rollout plan | doc_id: doc1 | version 2" in out and "Steps to ship" in out, f"list_documents\n{out}")
ok(server.list_documents("budget") == "No documents matched.", "list_documents: words that match nothing")
out = server.read_document("doc1")
ok(out.startswith("# Export rollout plan") and "1. Flag on in staging" in out and "is not shown" in out
   and len(out) < server.MAX_DOCUMENT_CHARS + 1000, "read_document: long ones are cut")
ok("version 1 of 2" in server.read_document("doc1", version=1), "read_document: an earlier version")
ok(fails(server.read_document, "nope", words="no such"), "read_document: an unknown document")

out = server.ask_history()
ok("And the rollback? | done" in out and "ask_id: a2" in out and "Turn the flag off." in out, f"ask_history\n{out}")
out = server.read_ask("a2")
ok(out.index("How do we ship the export?") < out.index("And the rollback?") and "Behind a flag." in out,
   f"read_ask: the conversation, oldest first\n{out}")
print("all good")
