"""Note Station -> Markdown import: what each note becomes, attachments, to-dos, what's skipped, and running it again
(unchanged notes left alone, changed ones updated, ones edited in the new store kept)."""
import json
import os
import tempfile
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from notesearch import importer
from notesearch.hub.notes import NoteStore, _front, _parse
from notesearch.notestation import encode_name

root = Path(tempfile.mkdtemp())
ns, out = root / "notes", root / "import"
U = "1000001"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def item(iid, category, parent, ctime, fields=None, metatext=None, binaries=None):
    folder = ns / f"{U}_{iid}"
    (folder / "version" / "text").mkdir(parents=True, exist_ok=True)
    (folder / "basic.json").write_text(json.dumps({"basic": {"category": category, "parent_id": parent, "ctime": ctime, "acl": {}}}))
    (folder / "git_info.json").write_text(json.dumps({"commit_cnt": 1}))
    (folder / "metatext.json").write_text(json.dumps({"metatext": metatext or {}}))
    for k, v in (fields or {}).items():
        (folder / "version" / "text" / encode_name(k)).write_text(json.dumps(v))
    for name, data in (binaries or {}).items():
        (folder / "metabinary").mkdir(exist_ok=True)
        (folder / "metabinary" / encode_name(name)).write_bytes(data)
    return f"{U}_{iid}"


ROOTP = f"{U}_#00000000"
work = item("NBW", "notebook", ROOTP, 1700000000, {"title": "Work"})
plan = item("P1", "note", work, 1796100000, {
    "title": "Release plan", "tag": ["release", "q1"],
    "content": "<div><b>Goals</b></div>"
               "<div><input class=\"syno-notestation-editor-checkbox\" type=\"checkbox\">Write the notes</div>"
               "<div><input class=\"syno-notestation-editor-checkbox syno-notestation-editor-checkbox-checked\" type=\"checkbox\">Tag the build</div>"
               "<div>See <a href=\"https://example.com/spec\">the spec</a> and https://example.com/raw</div>"
               "<ul><li>first</li><li>second<ul><li>nested</li></ul></li></ul>"
               "<table><tr><td>Step</td><td>Owner</td></tr><tr><td>Deploy</td><td>Sam | Ops</td></tr></table>"
               "<div><img ref=\"REF1\" src=\"webman/3rdparty/x\"></div>"
               "<div># not a heading</div><div>a&nbsp;b</div>",
    "attachment": {"_a1": {"md5": "md5one", "name": "diagram.png", "ref": "REF1", "type": "image/png"},
                   "_a2": {"md5": "md5two", "name": "budget.xlsx", "ref": "REF2"}}},
    binaries={"md5one": PNG, "md5two": b"PK sheet"})
item("SECRET", "note", work, 1796100000, {"title": "Passwords", "content": "U2FsdGVkX1...", "encrypt": True})
item("OLD", "note", work, 1796100000, {"title": "Old idea", "content": "<div>gone</div>", "recycle": True})
item("T1", "todo", ROOTP, 1796200000, {"title": "x"}, {"title": "Ship it", "done": False, "due_date": "2026-12-12", "note_id": plan})
item("T2", "todo", ROOTP, 1796200001, {"title": "y"}, {"title": "Renew the domain", "done": True})

r = importer.run(ns, out, log=lambda *_: None)
assert (r["notes"], r["new"], r["trashed"], r["encrypted"]) == (2, 1, 1, ["Passwords"]), r
assert r["attachments"] == 2 and not r["missing_attachments"] and r["todos"] == 2, r
md_files = sorted(p.name for p in out.glob("n_*.md"))
assert len(md_files) == 2 and "n_00000000_todos0.md" in md_files, md_files
note = next(p for p in out.glob("n_2*.md"))
meta, body = _parse(note.read_text(encoding="utf-8"))
print(body)
assert meta["title"] == "Release plan" and meta["notebook"] == "Work" and meta["tags"] == ["release", "q1"], meta
assert meta["source"] == f"notestation:{plan}" and meta["created"] == 1796100000, meta
for expected in ["**Goals**", "- [ ] Write the notes", "- [x] Tag the build", "[the spec](https://example.com/spec)",
                 "https://example.com/raw", "- first", "  - nested", "| Step | Owner |", "| --- | --- |", "| Deploy | Sam \\| Ops |",
                 "![diagram.png](files/diagram.png)", "\\# not a heading", "a b",
                 "**Attachments**", "- [budget.xlsx](files/budget.xlsx)", "## To-dos", "- [ ] Ship it (due 2026-12-12)"]:
    assert expected in body, (expected, body)
assert (out / "files" / note.stem / "diagram.png").read_bytes() == PNG
loose = _parse((out / "n_00000000_todos0.md").read_text(encoding="utf-8"))[1]
assert "- [x] Renew the domain" in loose and "Ship it" not in loose, loose
assert set(r["features"]) >= {"checklists", "tables", "images", "lists"} and r["spot_check"][0]["title"] == "Release plan", r

# the note store reads it, and keeps where it came from through an edit
store = NoteStore(out, ZoneInfo("UTC"))
got = store.get(note.stem)
assert got["title"] == "Release plan" and got["files"] == ["budget.xlsx", "diagram.png"], got

# again: nothing changed
r2 = importer.run(ns, out, log=lambda *_: None)
assert (r2["new"], r2["updated"], r2["unchanged"]) == (0, 0, 1), r2

# changed in Note Station: updated
time.sleep(0.02)
(ns / plan / "version" / "text" / encode_name("content")).write_text(json.dumps("<div>Rewritten</div>"))
os.utime(ns / plan / "git_info.json")
r3 = importer.run(ns, out, log=lambda *_: None)
assert r3["updated"] == 1 and "Rewritten" in note.read_text(encoding="utf-8"), r3

# edited in the new store since: left alone, and reported
store.update(note.stem, {"body": "My own edit", "base_modified": store.get(note.stem)["modified"]})
assert _parse(note.read_text(encoding="utf-8"))[0]["source"] == f"notestation:{plan}", "the edit keeps the source"
time.sleep(0.02)
os.utime(ns / plan / "git_info.json")
r4 = importer.run(ns, out, log=lambda *_: None)
assert r4["edited_since_import"] == ["Release plan"] and "My own edit" in note.read_text(encoding="utf-8"), r4

# Note Station is only read
assert not list(ns.rglob("*.md")) and json.loads((ns / plan / "version" / "text" / encode_name("content")).read_text()) == "<div>Rewritten</div>"
# the hub shows the dry run read-only: report, notes, a note and its image (and nothing when there's no preview)
from starlette.testclient import TestClient
from notesearch.hub.app import Publisher, build_app
from notesearch.hub.store import HubDB
from notesearch import web
hub_data = root / "hub-data"
(hub_data / "import-preview").mkdir(parents=True)
db = HubDB(hub_data / "hub.db")
pub = Publisher(db, None, root / "pub")
pub.notes = NoteStore(hub_data / "notes", ZoneInfo("UTC"), on_change=pub.notes_changed)
c = TestClient(build_app(db, pub.notes, pub, "a" * 40, "i" * 40)); A = {"Authorization": "Bearer " + "a" * 40}
assert c.get("/notes-preview", headers=A).json() == {"notes": [], "report": None}
importer.main(["--from", str(ns), "--to", str(hub_data / "import-preview")])
pv = c.get("/notes-preview", headers=A).json()
assert pv["report"]["notes"] == 2 and len(pv["notes"]) == 2, pv
nid = next(n["id"] for n in pv["notes"] if n["title"] == "Release plan")
got = c.get(f"/notes-preview/{nid}", headers=A).json()
assert "Rewritten" in got["body"] and got["files"] == ["budget.xlsx", "diagram.png"], got
assert c.get(f"/notes-preview/{nid}/files/diagram.png", headers=A).content == PNG
assert c.put(f"/notes-preview/{nid}", headers=A, json={"body": "x"}).status_code == 405, "read only"
allowed = lambda m, path: any(mm == m and rx.fullmatch(path) for mm, rx in web.HUB_ALLOWED)
assert allowed("GET", "notes-preview") and allowed("GET", f"notes-preview/{nid}") and allowed("GET", f"notes-preview/{nid}/files/diagram.png")
assert not allowed("PUT", f"notes-preview/{nid}") and not allowed("DELETE", f"notes-preview/{nid}")

# daily notes get their day, so the Day page uses them: one per day, and a day with a note of its own keeps it
from notesearch.hub.day import Day
ns, out2 = root / "notes2", root / "import2"
daily = item("NBD", "notebook", ROOTP, 1700000000, {"title": "Daily Notes"})
d1 = item("D1", "note", daily, 1792000000, {"title": "Daily 10/26/26", "content": "<div>Standup notes</div>"})
item("D1B", "note", daily, 1792000100, {"title": "Daily 10/26/26", "content": "<div>A second copy</div>"})
item("D2", "note", daily, 1792100000, {"title": "10/27/26", "content": "<div>Planning</div>"})
item("D3", "note", work, 1792200000, {"title": "10/28/26", "content": "<div>Not a daily note</div>"})
item("D4", "note", daily, 1792300000, {"title": "Daily 10/29/26", "content": "<div>Imported</div>"})
item("D5", "note", work, 1792400000, {"title": "Daily 2/30/26", "content": "<div>No such day</div>"})
store2 = NoteStore(out2, ZoneInfo("UTC"))
mine = store2.create({"title": "Daily 10/29/26", "notebook": "Daily Notes", "body": "Written on the Day page"})
p = out2 / f"{mine['id']}.md"
m, b = _parse(p.read_text(encoding="utf-8"))
p.write_text(_front({**m, "day": "2026-10-29"}, b), encoding="utf-8")
r5 = importer.run(ns, out2, log=lambda *_: None)
by_title = {}
for n in store2.list():
    by_title.setdefault(n["title"], []).append(n.get("day") or "")
assert sorted(by_title["Daily 10/26/26"]) == ["", "2026-10-26"], by_title
assert by_title["10/27/26"] == ["2026-10-27"] and by_title["10/28/26"] == [""] and by_title["Daily 2/30/26"] == [""], by_title
assert sorted(by_title["Daily 10/29/26"]) == ["", "2026-10-29"], by_title
assert r5["daily_notes"] == 2 and len(r5["days_taken"]) == 2, r5
day = Day(HubDB(root / "day.db"), store2, None, ZoneInfo("UTC"))
assert "Standup notes" in day.daily("2026-10-26")["body"], "the first one is the day's note"
assert day.daily("2026-10-29")["body"].strip() == "Written on the Day page", "the day's own note is kept"
again = importer.run(ns, out2, log=lambda *_: None)
assert again["unchanged"] == r5["new"] and again["daily_notes"] == 0, again
print("ALL IMPORTER CHECKS PASSED")
