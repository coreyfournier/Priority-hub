import sys, tempfile
from pathlib import Path
from notesearch.hub.store import HubDB, clean_item
db = HubDB(Path(tempfile.mkdtemp()) / "hub.db")
c = db.save_connector("zoom-agent", {"type": "push", "runs_on": "", "enabled": False, "settings": {}, "secrets": {}})
assert c["runs_on"] == "push" and c["enabled"], c
db.save_connector("mail", {"type": "outlook_com", "runs_on": "work-pc"})
assert [x["name"] for x in db.config_for("work-pc")] == ["mail"] and db.config_for("push") == []
assert db.connector_type("zoom-agent") == "push"
db.upsert("zoom-agent", [clean_item({"id": "u1|summary", "kind": "meeting", "title": "x", "body": "y", "occurred": "2026-12-04T15:00:00Z"})])
row = next(x for x in db.connectors() if x["name"] == "zoom-agent")
assert row["items"] == 1 and row["last_received"], row
print("PUSH OK")
