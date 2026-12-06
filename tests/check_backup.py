"""Nightly database backups: a consistent copy even while the database is being written, old copies rotated out, the
status the Storage page shows, and Storage not measuring the copies as databases."""
import sqlite3
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path

from notesearch import backup, storage

root = Path(tempfile.mkdtemp())
db = root / "hub.db"
conn = sqlite3.connect(db, check_same_thread=False)
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, body TEXT)")
conn.executemany("INSERT INTO items (body) VALUES (?)", [("x" * 500,)] * 20000)
conn.commit()

# keep writing while the copy is taken
stop = threading.Event()
def writer():
    while not stop.is_set():
        conn.execute("INSERT INTO items (body) VALUES (?)", ("y" * 500,))
        conn.commit()
t = threading.Thread(target=writer)
t.start()
dest = backup.backup_db(db, root / "backups", keep=3)
stop.set()
t.join()

copy = sqlite3.connect(dest)
assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
n = copy.execute("SELECT count(*) FROM items").fetchone()[0]
assert n >= 20000, n
copy.close()
assert not list((root / "backups").glob("*.partial")), "no half-written copy left behind"

# one copy per day, the newest `keep` kept
for days_ago in range(1, 6):
    backup.backup_db(db, root / "backups", keep=3, when=datetime.now() - timedelta(days=days_ago))
names = sorted(p.name for p in (root / "backups").glob("hub-*.db"))
assert len(names) == 3 and names[-1] == dest.name, names

# a missing database is skipped, a broken one reported, neither stops the others
(root / "broken.db").write_text("not a database")
res = backup.run_all({db: 3, root / "missing.db": 3, root / "broken.db": 3}, root / "backups")
assert "missing.db" not in res and res["broken.db"].startswith("failed") and res["hub.db"].endswith(".db"), res

st = backup.status(root / "backups")
assert st["copies"] == 3 and st["newest_at"] and st["bytes"] > 0, st

# Storage: the folder size includes the copies, but they aren't measured as databases; the backups are reported
m = storage.measure({"Hub data": root})["folders"]["Hub data"]
assert [d["name"] for d in m["databases"]] == ["broken.db", "hub.db"] or [d["name"] for d in m["databases"]] == ["hub.db"], m["databases"]
assert m["backups"]["copies"] == 3 and m["bytes"] > db.stat().st_size * 3, m
print("ALL BACKUP CHECKS PASSED")
