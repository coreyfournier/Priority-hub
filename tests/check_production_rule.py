"""Production counts as urgent only when it's the subject and something is wrong with it."""
import sys, tempfile
from datetime import date
from pathlib import Path
from notesearch.hub.priority import Priorities, prod_problem
from notesearch.hub.store import HubDB

RAD = ("What Model.Pipeline is. Prod runs a daily scoring job that writes one parquet file per model. / Each model's code lives "
       "under models/<family>/code/ and is exactly what runs in production. / Neither PR changes prod. Both only touch the "
       "research and pre-release profiles. / Many rules are enforced by tests, so a failing test usually means a rule was broken. "
       "/ It fixes a bug that silently blanked two datetime features in the Risk model. It doesn't change prod.")
assert prod_problem(RAD) is None, prod_problem(RAD)
for bad in ["Prod is down for Acme Payroll employers", "We are seeing 500s in production since the deploy",
            "Production transfers are failing, can you look?", "There is an issue in prod with duplicate pay cycles",
            "Customers are hitting errors on the live site"]:
    assert prod_problem(bad), bad
for ok in ["No impact on production.", "the prod deploy is scheduled for Friday", "Fixed the bug in QA; prod is unaffected",
           "Prod runs a daily scoring job."]:
    assert not prod_problem(ok), ok

T = date(2026, 12, 4)
db = HubDB(Path(tempfile.mkdtemp()) / "hub.db")
pr = Priorities(db, db.settings, "", "", "", "", ["Jordan"], today=lambda: T)
def cand(text):
    return {"key": "k", "kind": "chat", "title": "Chat with Morgan Hale (2026-12-03)", "detail": "From Morgan Hale", "text": text,
            "date": "2026-12-03", "due": None, "people": [], "note_id": "", "section_id": "", "url": "", "waiting": True,
            "extra": {"tagged_by": "Morgan Hale"}}
score, reasons, _ = pr._score(cand(RAD), db.settings(), None)
assert not any("urgent" in r for r in reasons), reasons
score2, reasons2, _ = pr._score(cand("Prod is down for Acme Payroll employers, can you look?"), db.settings(), None)
assert any("production problem" in r for r in reasons2) and score2 > score, (reasons2, score2, score)
print(f"Morgan: {score} {reasons} | real prod problem: {score2} {reasons2}")
print("ALL PROD TESTS PASSED")
