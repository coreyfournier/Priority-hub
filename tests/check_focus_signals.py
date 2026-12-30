"""Focus's requests in emails and chats come from facts stored per message: worked out when a message arrives or
changes (or your names, the watched reports or the rules do), reused otherwise; what depends on other messages (a
chat answered on a later day) is applied when the list is read."""
import hashlib
import tempfile
import time
from datetime import date
from pathlib import Path

from notesearch.hub import priority
from notesearch.hub.priority import Priorities
from notesearch.hub.store import HubDB

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


tmp = Path(tempfile.mkdtemp())
db = HubDB(tmp / "hub.db")
pr = Priorities(db, lambda: db.settings(1), "", "", "", "", ["Jordan Lee"], today=lambda: date.today())
now = time.time()
day = lambda d: time.strftime("%Y-%m-%d", time.localtime(now - d * 86400))


def item(ext, kind, title, body, people, ago_days, container=""):
    return {"external_id": ext, "kind": kind, "title": title, "body": body, "format": "text", "url": "",
            "container": container or ("Teams chat" if kind == "chat" else "Inbox"), "people": people,
            "occurred": now - ago_days * 86400, "modified": now - ago_days * 86400, "metadata": {},
            "hash": hashlib.sha1(body.encode()).hexdigest()}


db.upsert("teams", [
    item("c1|a", "chat", f"Chat with Sam Rivera ({day(2)})", "09:00 Sam Rivera: can you send the report?", ["Sam Rivera"], 2),
    item("c2|a", "chat", f"Chat with Priya Shah ({day(3)})", "10:00 Priya Shah: could you review my PR?", ["Priya Shah"], 3),
    item("c2|b", "chat", f"Chat with Priya Shah ({day(1)})", "11:00 Jordan Lee: done, merged", ["Priya Shah"], 1),
], 1)
db.upsert("mail", [item("m1", "email", "Budget", "From: Robin Park\n\nPlease approve the budget.", ["Robin Park"], 1)], 1)

calls = []
real = Priorities._request_facts
Priorities._request_facts = lambda self, r: calls.append(r["item_id"]) or real(self, r)

keys = sorted(c["title"] for c in pr._requests())
ok(keys == ["Budget", f"Chat with Sam Rivera ({day(2)})"], "requests (a chat answered on a later day left out)", keys)
ok(len(calls) == 4, "each message worked out once", calls)

calls.clear()
pr._requests()
ok(calls == [], "then reused", calls)

# a message changes: only it is worked out again
db.upsert("teams", [item("c1|a", "chat", f"Chat with Sam Rivera ({day(2)})", "09:00 Sam Rivera: thanks, all good",
                         ["Sam Rivera"], 2)], 1)
keys = sorted(c["title"] for c in pr._requests())
ok(len(calls) == 1 and keys == ["Budget"], "a changed message is worked out again", (calls, keys))

# your names change: everything is read again with them
calls.clear()
db.update_settings({"my_names": ["Jordan", "JL"]}, 1)
pr._requests()
ok(len(calls) == 4, "a change to your names reads every message again", calls)

# the rules change: likewise
calls.clear()
priority.SIGNAL_RULES = "test"
pr._requests()
ok(len(calls) == 4, "new rules read every message again", calls)

# stored facts survive a restart (another Priorities over the same hub.db)
calls.clear()
again = Priorities(db, lambda: db.settings(1), "", "", "", "", ["Jordan Lee"], today=lambda: date.today())
again._requests()
ok(calls == [], "stored facts are kept across restarts", calls)
# next steps: merging repeats is done again only when the steps change
step = lambda k, text, d: {"key": k, "text": text, "date": d, "due": None, "meeting": "Weekly sync", "note_id": "n1",
                           "section_id": "", "url": "", "quote": "", "owner": "Jordan Lee", "mine": True}
steps = [step("s1", "Send the egress IP to the vendor", "2026-12-01"),
         step("s2", "send the egress IP to the vendor", "2026-12-08"),
         step("s3", "Review the routing approach", "2026-12-08")]
again.next_steps = lambda days=30, mine_only=False: {"items": [dict(s) for s in steps]}
compared = []
real_same = priority.same_step
priority.same_step = lambda a, b: compared.append(1) or real_same(a, b)
first = again._steps()
ok([s["key"] for s in first] == ["s1", "s3"] and first[0]["extra"]["same_as"] == ["s2"], "repeats merged", first)
n_first = len(compared)
first[0]["extra"]["same_as"].append("changed by a caller")
second = again._steps()
ok(len(compared) == n_first and second[0]["extra"]["same_as"] == ["s2"], "then reused, unharmed by callers", second)
steps.append(step("s4", "Book the offsite", "2026-12-09"))
ok(len(again._steps()) == 3 and len(compared) > n_first, "a new step: merged again")
print(f"{checks} checks: ALL FOCUS SIGNAL CHECKS PASSED")
