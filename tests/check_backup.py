"""Nightly database backups: a consistent copy even while the database is being written, always under one name
(<name>-nightly.db, so a backup tool versions one file), dated copies from before and retired databases' copies
removed, the status the Storage page shows, and Storage not measuring the copies as databases."""
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

from notesearch import backup, storage

root = Path(tempfile.mkdtemp())
dest_dir = root / "backups"
db = root / "hub.db"
conn = sqlite3.connect(db, check_same_thread=False)
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, body TEXT)")
conn.executemany("INSERT INTO items (body) VALUES (?)", [("x" * 500,)] * 20000)
conn.commit()

# copies from the earlier, dated scheme (and of code.db, no longer copied)
dest_dir.mkdir()
for name in ("hub-2026-12-06.db", "hub-2026-12-07.db", "code-2026-12-08.db", "enrich-2026-12-08.db"):
    (dest_dir / name).write_bytes(b"old")

# keep writing while the copy is taken
stop = threading.Event()


def writer():
    while not stop.is_set():
        conn.execute("INSERT INTO items (body) VALUES (?)", ("y" * 500,))
        conn.commit()


t = threading.Thread(target=writer, daemon=True)
t.start()
try:
    dest = backup.backup_db(db, dest_dir)
finally:
    stop.set()
    t.join()

assert dest.name == "hub-nightly.db", dest
copy = sqlite3.connect(dest)
assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
n = copy.execute("SELECT count(*) FROM items").fetchone()[0]
assert n >= 20000, n
copy.close()
assert not list(dest_dir.glob("*.partial")), "no half-written copy left behind"
assert not list(dest_dir.glob("hub-????-??-??.db")), "the dated copies of hub.db are gone"
assert (dest_dir / "enrich-2026-12-08.db").exists(), "another database's copies are left alone"

# the next night replaces the same file
first = dest.stat().st_mtime_ns
time.sleep(0.05)
conn.execute("INSERT INTO items (body) VALUES ('z')")
conn.commit()
again = backup.backup_db(db, dest_dir)
assert again == dest and dest.stat().st_mtime_ns > first and len(list(dest_dir.glob("hub-*.db"))) == 1

# a retired database's copies go (dated or not); nothing else does
(dest_dir / "code-nightly.db").write_bytes(b"old")
gone = backup.retire(dest_dir, ["code"])
assert sorted(gone) == ["code-2026-12-08.db", "code-nightly.db"], gone
assert dest.exists() and (dest_dir / "enrich-2026-12-08.db").exists()

# a missing database is skipped, a broken one reported, neither stops the others
(root / "broken.db").write_text("not a database")
res = backup.run_all([db, root / "missing.db", root / "broken.db"], dest_dir)
assert "missing.db" not in res and res["broken.db"].startswith("failed") and res["hub.db"].endswith("hub-nightly.db"), res
assert backup.newest(dest_dir, "hub") and backup.newest(dest_dir, "missing") is None

st = backup.status(dest_dir)
assert st["copies"] == 2 and st["newest_at"] and st["bytes"] > 0, st  # hub-nightly.db and the old enrich copy

# Storage: the folder size includes the copies, but they aren't measured as databases; the backups are reported
m = storage.measure({"Hub data": root})["folders"]["Hub data"]
assert [d["name"] for d in m["databases"]] in (["broken.db", "hub.db"], ["hub.db"]), m["databases"]
assert m["backups"]["copies"] == 2 and m["bytes"] > db.stat().st_size * 2, m
print("ALL BACKUP CHECKS PASSED")
