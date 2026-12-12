"""Turning Note Station off (Settings › Sources, "Search Note Station notes"): the hub publishes the switch in its
snapshot, the indexer stops reading Note Station and removes its notes, notebooks and attached documents from search,
and the hub's own notes stay. Turned on again, they come back. Only an admin changes it, and it must be true or false."""
import json
import os
import tempfile
import time
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(tempfile.mkdtemp())
notes, data, published, local, hub = (ROOT / n for n in ("notes", "data", "published", "local", "hub"))
for p in (notes, data, published, local):
    p.mkdir(parents=True)
os.environ.update(NOTES_DIR=str(notes), DATA_DIR=str(data), PUBLISHED_DIR=str(published), LOCAL_DIR=str(local),
                  HUB_DIR=str(hub), OWNER_NAMES="Jordan Lee", TZ="Europe/London", MCP_TOKEN="x" * 40,
                  NOTE_STATION_USERS="")

from notesearch import config, core, indexer, sources  # noqa: E402
from notesearch.hub.app import Publisher  # noqa: E402
from notesearch.hub.notes import NoteStore  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402
from notesearch.notestation import encode_name  # noqa: E402
from notesearch.repos import notes as notes_repo  # noqa: E402
from notesearch.users import OWNER  # noqa: E402

core.reader.check_every = 0  # read each new snapshot at once
checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


U = "1000001"


def item(iid, category, parent, ctime, fields=None):
    f = notes / f"{U}_{iid}"
    (f / "version" / "text").mkdir(parents=True, exist_ok=True)
    (f / "basic.json").write_text(json.dumps({"basic": {"category": category, "parent_id": parent, "ctime": ctime,
                                                        "acl": {}}}))
    (f / "git_info.json").write_text(json.dumps({"commit_cnt": 1}))
    (f / "metatext.json").write_text(json.dumps({"metatext": {}}))
    for k, v in (fields or {}).items():
        (f / "version" / "text" / encode_name(k)).write_text(json.dumps(v))
    return f"{U}_{iid}"


ROOTP = f"{U}_#00000000"
nb = item("NB", "notebook", ROOTP, 1796000000, {"title": "Vendors"})
ns_note = item("V1", "note", nb, 1796100000, {"title": "Vendor kickoff",
                                              "content": "<div>Kickoff with the quokka vendor.</div>"})

# the hub: settings, one note of its own, and the snapshot the indexer reads
db = HubDB(ROOT / "hub.db")
ok(db.settings()["index_note_station"] is True, "Note Station is searched by default")
store = NoteStore(ROOT / "hub-notes", ZoneInfo("UTC"))
store.create({"title": "Wombat plan", "notebook": "Work", "body": "The wombat plan for next quarter."})
db.update_settings({"index_notes": True})
pub = Publisher(db, store, hub)
pub.publish()
ok(sources.load_settings(hub, sources.snapshot_id(hub)) == {"note_station": "on"}, "the snapshot says on")

cfg = config.load()
ix = indexer.Indexer(cfg)
ix.sync()


def found(words):
    return {h["title"] for h in core.search(words, user=OWNER)["results"]}


def notebooks():
    conn = notes_repo.connect(cfg.data_dir / "notes.db")
    try:
        return {r[0] for r in conn.execute("SELECT name FROM notebooks")}
    finally:
        conn.close()


ok(found("quokka") == {"Vendor kickoff"} and found("wombat") == {"Wombat plan"}, "both are searched")
ok("Vendors" in notebooks(), "Note Station's notebook is known")

# off: Note Station's notes leave search; the hub's stay
for bad in ("no", 0, None):
    try:
        db.update_settings({"index_note_station": bad})
        ok(False, f"{bad!r} refused")
    except ValueError as e:
        ok("true or false" in str(e), "only true or false", str(e))
db.conn.execute("INSERT INTO users (id, name, is_admin, created) VALUES (2, 'Priya Shah', 0, ?)", (time.time(),))
db.conn.commit()
try:
    db.update_settings({"index_note_station": False}, 2)
    ok(False, "someone who isn't an admin can't turn it off")
except ValueError as e:
    ok("admin" in str(e), "only an admin turns it off", str(e))
db.update_settings({"index_note_station": False})
ok(db.settings(2)["index_note_station"] is False, "it applies to everyone")
pub.publish()
ok(sources.load_settings(hub, sources.snapshot_id(hub)) == {"note_station": "off"}, "the snapshot says off")
ok(ix.sync() is True, "the indexer acts on it")
ok(found("quokka") == set(), "Note Station's note is no longer found", found("quokka"))
ok(found("wombat") == {"Wombat plan"}, "the hub's note still is")
ok("Vendors" not in notebooks(), "nor its notebook", notebooks())
ok(ix.sync() is False, "nothing more to do after that")

# Note Station changing while off is ignored; Note Station gone entirely doesn't matter either
item("V2", "note", nb, 1796200000, {"title": "Vendor follow-up", "content": "<div>Another quokka call.</div>"})
ok(ix.sync() is False and found("quokka") == set(), "a new Note Station note isn't read while off")
notes.rename(ROOT / "notes-away")
ok(ix.sync() is False, "the Note Station folder isn't needed while off")
(ROOT / "notes-away").rename(notes)

# on again: everything comes back
db.update_settings({"index_note_station": True})
pub.publish()
ok(ix.sync() is True, "turned on again")
ok(found("quokka") == {"Vendor kickoff", "Vendor follow-up"}, "Note Station's notes are found again", found("quokka"))
ok("Vendors" in notebooks(), "and its notebook")

# a snapshot from before the switch existed counts as on
ok(sources.load_settings(hub, "") == {}, "no snapshot: no settings (on)")

print(f"ok: {checks} checks")
