"""Commitments written as plain text in the user's own recent notes become next steps owned by "me", dated relative to
the note: only notes with commitment wording are sent to the model, with the note's date and weekday."""
import datetime
import json
import sqlite3

from notesearch.enrich.enrichers import _COMMITMENT, NOTE_STEPS_SYSTEM, NEXT_STEPS_SYSTEM, NextSteps
from notesearch.repos.notes_snapshot import SqliteNotesSnapshot

DESK = "Reviewed two of Alex's PRs. Left comments on them.\nWhat can we do by Monday.\nSomeone needs to watch the desk.\n" \
       "Who owns it on our side, Sam and I will name someone."
assert _COMMITMENT.search(DESK)
for plain in ("Reviewed two PRs. Left comments.", "Lunch with the team was good", "- [ ] buy milk"):
    assert not _COMMITMENT.search(plain), plain
for yes in ("I'll send the deck", "we need to pick a date", "send it by Friday", "Follow-up with Sam", "I will ask"):
    assert _COMMITMENT.search(yes), yes

today = datetime.date.today()
db = sqlite3.connect(":memory:")
db.row_factory = sqlite3.Row
db.execute("CREATE TABLE documents (doc_id TEXT, title TEXT, text TEXT, category TEXT, meeting_date TEXT)")
rows = [("n1", "Daily", DESK, "note", (today - datetime.timedelta(days=3)).isoformat()),
        ("n2", "Old", "I will do it by Monday", "note", (today - datetime.timedelta(days=200)).isoformat()),
        ("n3", "Plain", "Reviewed two PRs. Left comments on them.", "note", today.isoformat()),
        ("t1", "Standup", "x" * 300, "transcript", today.isoformat())]
db.executemany("INSERT INTO documents VALUES (?, ?, ?, ?, ?)", rows)


class FakeOllama:
    def __init__(self):
        self.calls = []

    def generate_on(self, endpoint, prompt, system, **kw):
        self.calls.append((prompt, system))
        return json.dumps({"next_steps": [{"text": "Name who watches the desk, with Priya", "owner": "me",
                                           "due": "2026-12-07", "quote": "Sam and I will name someone"}]})


o = FakeOllama()
ns = NextSteps(o)
inputs = ns.inputs(SqliteNotesSnapshot.on(db), {}, None)
ids = sorted(i.key if hasattr(i, "key") else i[0] for i in inputs)
assert ids == ["n1", "t1"], ids  # the old note and the plain note are not sent

settings = {"endpoint": "cloud", "model": "m", "max_chars": 10_000, "max_items": 40}
note = next(i for i in inputs if (getattr(i, "key", None) or i[0]) == "n1")
res = ns.process(note, settings)
prompt, system = o.calls[-1]
assert system == NOTE_STEPS_SYSTEM and "Written on:" in prompt and "(" in prompt.splitlines()[1], prompt[:200]
assert res.data["steps"][0]["owner"] == "me" and res.data["steps"][0]["due"] == "2026-12-07", res.data
ns.process(next(i for i in inputs if (getattr(i, "key", None) or i[0]) == "t1"), settings)
assert o.calls[-1][1] == NEXT_STEPS_SYSTEM

# the hub counts "me" as the user
from notesearch.hub.priority import Priorities
p = Priorities.__new__(Priorities)
p.my_names = lambda: ["pat lee", "pat"]
assert p.is_mine("me") and p.is_mine("Me") and p.is_mine("Pat") and not p.is_mine("Priya")
print("note commitments ok")
