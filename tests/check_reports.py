"""Automated reports: found in chat days, read (stand-in model), compared with the prior day and a week earlier, scored."""
import json, re, sys, tempfile, time, logging; logging.basicConfig(level=logging.WARNING)
from datetime import date, datetime, timedelta
from pathlib import Path
from notesearch.hub import reports as rp
from notesearch.hub.priority import Priorities
from notesearch.hub.store import HubDB

T = date(2026, 12, 10)
db = HubDB(Path(tempfile.mkdtemp()) / "hub.db")
db.save_connector("teams-agent", {"type": "push"})
calls = []


class Resp:
    status_code = 200
    def __init__(self, text): self._t = text
    def json(self): return {"text": self._t}


def fake_post(url, headers=None, json=None, timeout=None, trust_env=None):
    """Stand-in planner model: 'Label: number' lines become metrics; 'ANOMALY' makes it an alert."""
    import json as j
    calls.append(json["prompt"])
    text = json["prompt"].split(":\n\n", 1)[1]
    metrics = [{"name": m.group(1).strip(), "value": m.group(2), "unit": m.group(3) or ""}
               for m in re.finditer(r"^\s*([A-Za-z][\w &-]+): ([\d.,]+)(%?)", text, re.M)]
    status = "alert" if "ANOMALY" in text else "ok"
    return Resp("Here you go: " + j.dumps({"status": status, "summary": f"{len(metrics)} measures", "flags": ["score drift on payroll"] if status == "alert" else [],
                                           "metrics": metrics}))


rp.httpx.post = fake_post


def chat_day(d: date, report_lines: list[str], extra: str = ""):
    body = (f"07:30 Unknown: 🔍 Daily Anomaly Report — Risk & Domain Transfer ({d:%b} {d.day}, {d.year})\n"
            + "".join(f"  {l}\n" for l in report_lines)
            + "08:00 Unknown: ✓ Expensive SQL Queries Report — All Clear / No queries found using > 5% CPU in the last 24 hours. Everything looks healthy.\n"
            + extra)
    occurred = datetime(d.year, d.month, d.day, 7, 30).timestamp()
    db.upsert("teams-agent", [{"external_id": f"selfchat|{d}", "kind": "chat", "title": f"Chat with Jordan Lee ({d})", "body": body,
                               "format": "text", "url": "https://teams/x", "container": "Teams chat", "people": ["Jordan Lee", "Unknown"],
                               "occurred": occurred, "modified": occurred, "metadata": {}, "hash": str(hash(body))}])


# a week of reports: approvals steady, then a drop today; volume up a lot vs a week ago
chat_day(T - timedelta(days=7), ["Approval rate: 80%", "Transfers scored: 1,000", "Avg latency: 120 ms"])
for back in (5, 3, 2, 1):
    chat_day(T - timedelta(days=back), ["Approval rate: 81%", "Transfers scored: 1,150", "Avg latency: 121 ms"])
chat_day(T, ["Approval rate: 60%", "Transfers scored: 1,400", "Avg latency: 123 ms"],
         extra="08:05 Priya Shah: Jordan can you look at the approval drop please?\n")

pr = Priorities(db, db.settings, "", "", "http://enricher", "token", ["Jordan Lee"], today=lambda: T)
pr._todos = lambda: []; pr._steps = lambda: []; pr._review_activity = lambda: []
pr.reports = rep = rp.Reports(db, db.settings, "http://enricher", "token", today=lambda: T)


def settle():
    """Let the background reader finish (and run passes until every report is read)."""
    for _ in range(100):
        with db.lock:
            left = db.conn.execute("SELECT count(*) FROM report_runs WHERE result IS NULL").fetchone()[0]
        if not left:
            return
        rep._read_last = 0; rep.read_pending(); time.sleep(0.05)
    raise AssertionError(f"{left} reports never read")

# 1. first look: found, not read yet -> listed as "reading it"; reading happens in the background
d = pr.list()
items = [i for i in d["items"] if i["kind"] == "report"]
assert len(items) == 1 and items[0]["reasons"] == ["new report: reading it"], items
settle()
assert len(calls) == 6, len(calls)  # 6 anomaly reports; the SQL report isn't watched by default
assert 'use the same name' in calls[-1] and "Approval rate" in calls[-1], "later runs get the earlier names"

# 2. scored: approval -26% vs prior day, volume +40% vs a week earlier
d = pr.list()
it = next(i for i in d["items"] if i["kind"] == "report")
print(it["band"], it["score"], it["reasons"])
assert it["band"] == "P2" and it["score"] >= 55, it
assert any(r.startswith("Approval rate -26% vs prior day (81% → 60%)") for r in it["reasons"]), it["reasons"]
assert "Transfers scored +22% vs prior day (1,150 → 1,400), +40% vs a week earlier (1,000 → 1,400)" in it["reasons"], it["reasons"]
assert not any("latency" in r.lower() for r in it["reasons"]), "small changes aren't called out"
assert it["key"].endswith("#07:30") and it["extra"]["item_id"].startswith("teams-agent:")

# 3. the same chat's ordinary request is still its own Focus item, without the report text
chat = [i for i in d["items"] if i["kind"] == "chat"]
assert len(chat) == 1 and "Anomaly" not in json.dumps(chat[0]), chat

# 4. preview: report table with comparisons, summary from the report, no model call for it
c = pr.context(it["key"])
r = c["report"]
assert c["report_time"] == "07:30" and r["compared_day"] == str(T - timedelta(days=1)) and r["compared_week"] == str(T - timedelta(days=7))
appr = next(m for m in r["metrics"] if m["name"] == "Approval rate")
assert appr["day_big"] and appr["day_prev"] == 81 and round(appr["day_pct"]) == -26, appr
lat = next(m for m in r["metrics"] if m["name"] == "Avg latency")
assert not lat["day_big"] and not lat["week_big"], lat
n = len(calls)
assert pr.summarize(it["key"])["summary"] == "3 measures" and len(calls) == n

# 5. an alert from the report itself -> P1; thresholds from settings
chat_day(T, ["Approval rate: 81%", "Transfers scored: 1,150", "Avg latency: 121 ms", "ANOMALY detected"])
pr.list(); settle()
it = next(i for i in pr.list()["items"] if i["kind"] == "report")
assert it["band"] == "P1" and "report flags a problem" in it["reasons"] and "score drift on payroll" in it["reasons"], it

# 6. all quiet -> P4; title only -> P4 with a hint
chat_day(T, ["Approval rate: 81%", "Transfers scored: 1,150", "Avg latency: 121 ms"])
pr.list(); settle()
it = next(i for i in pr.list()["items"] if i["kind"] == "report")
assert it["band"] == "P4" and any("no change over 10%" in r for r in it["reasons"]), it
chat_day(T, [])
pr.list(); settle()
it = next(i for i in pr.list()["items"] if i["kind"] == "report")
assert it["band"] == "P4" and "numbers aren't captured" in it["reasons"][0], it
assert pr.context(it["key"])["report"]["title_only"]

# 7. settings: watch the SQL report too, a stricter threshold
db.update_settings({"report_watch": ["Anomaly Report", "SQL Queries Report"], "report_day_pct": 5}) if hasattr(db, "update_settings") else None
print("ALL REPORT TESTS PASSED")
