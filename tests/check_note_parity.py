"""A note is searched the same after moving from Note Station to the Notes tab: the same sections (one per bold line or
heading), people, dates, tags, checklists and links, its pictures (with the text already read from them), and its
attached PDFs and transcripts. Also: an uploaded file is picked up without editing the note, and a deleted note's
attachments leave search with it."""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(tempfile.mkdtemp())
notes, data, published, local, hub = (ROOT / n for n in ("notes", "data", "published", "local", "hub"))
for p in (notes, data, published, local):
    p.mkdir(parents=True)
os.environ.update(NOTES_DIR=str(notes), DATA_DIR=str(data), PUBLISHED_DIR=str(published), LOCAL_DIR=str(local),
                  HUB_DIR=str(hub), OWNER_NAMES="Jordan Lee", TZ="Europe/London", MCP_TOKEN="x" * 40,
                  NOTE_STATION_USERS="")

from notesearch import config, core, importer, indexer, sources  # noqa: E402
from notesearch.hub.app import Publisher  # noqa: E402
from notesearch.hub.notes import NoteStore  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402
from notesearch.notestation import encode_name  # noqa: E402
from notesearch.repos import notes as notes_repo  # noqa: E402
from notesearch.users import OWNER  # noqa: E402

core.reader.check_every = 0
checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


def make_pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [5 0 R] /Count 1 >>",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents 4 0 R >>"]
    out, offsets = b"%PDF-1.4\n", []
    for n, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 6\n0000000000 65535 f \n".encode() + b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    return out + f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


U = "1000001"
PNG, PDF = b"\x89PNG\r\n\x1a\n" + b"1" * 40, make_pdf("Statement of work for the ledger")
VTT = "\n".join(["WEBVTT", ""] + [f"00:00:{i:02d}.000 --> 00:00:{i + 2:02d}.000\nPriya Shah: Point number {i} about the axolotl tank.\n"
                                  for i in range(10, 40, 3)]).encode()
md5 = lambda b: hashlib.md5(b).hexdigest()


def item(iid, category, parent, ctime, fields, blobs=()):
    f = notes / f"{U}_{iid}"
    (f / "version" / "text").mkdir(parents=True)
    (f / "metabinary").mkdir()
    (f / "basic.json").write_text(json.dumps({"basic": {"category": category, "parent_id": parent, "ctime": ctime, "acl": {}}}))
    (f / "git_info.json").write_text(json.dumps({"commit_cnt": 1}))
    (f / "metatext.json").write_text(json.dumps({"metatext": {}}))
    for k, v in fields.items():
        (f / "version" / "text" / encode_name(k)).write_text(json.dumps(v))
    for b in blobs:
        (f / "metabinary" / encode_name(md5(b))).write_bytes(b)
    return f"{U}_{iid}"


BOX = '<input class="syno-notestation-editor-checkbox" type="checkbox">'
nb = item("NB", "notebook", f"{U}_#00000000", 1796000000, {"title": "Daily Notes"})
daily = item("D", "note", nb, 1796100000, {
    "title": "Daily 11/30/26", "tag": ["Robin Park", "budget"],
    "content": "<div>Started early</div><div><b>Sam 1:1</b></div><div>Talked about <b>hiring</b> plans</div>"
               f"<div>{BOX}Send the snake_case_list to Sam</div><div>&nbsp;</div>"
               "<div><b>Design review:</b></div><ul><li>See <a href=\"https://example.com/spec\">the spec</a></li>"
               "<li><b>Scope</b></li><li>smaller first</li></ul>"
               "<div><img ref=\"R1\" src=\"x\"></div><h2>Wrap up</h2><div># of people: 4</div>"
               "<div><b>Owner</b>: this line is mostly not bold, so it stays text in the section above it</div>"
               "<table><tr><td>Step</td><td>Who</td></tr><tr><td>Deploy</td><td>Priya</td></tr></table>",
    "attachment": {"_a1": {"md5": md5(PNG), "name": "white board.png", "ref": "R1", "type": "image", "ext": "png", "size": 48},
                   "_a2": {"md5": md5(PDF), "name": "Statement.pdf", "type": "binary", "ext": "pdf", "size": 9},
                   "_a3": {"md5": md5(VTT), "name": "standup.vtt", "type": "binary", "size": 9}}}, (PNG, PDF, VTT))
item("ONE", "note", nb, 1796200000, {"title": "Priya Shah 1:1", "content": "<div>Career talk</div>"})


def look():
    """What search knows, without ids."""
    conn = notes_repo.connect(cfg.data_dir / "notes.db")
    try:
        out = {}
        for d in conn.execute("SELECT doc_id, title, category, notebook, tags, meeting_date, attachments FROM documents ORDER BY title"):
            secs = conn.execute("SELECT section_id, heading, kind, meeting_date, people, text FROM sections WHERE doc_id = ? ORDER BY seq", (d[0],)).fetchall()
            secs = [s for s in secs if s[1] != "Attachments"]  # the importer lists the files it doesn't show inline
            out[d[1]] = {
                "doc": tuple(d[2:6]), "files": sorted((a["name"], a["type"], a["md5"]) for a in json.loads(d[6]).values()),
                "sections": [(s[0].rpartition("/")[2], s[1], s[2], s[3], sorted(json.loads(s[4]))) for s in secs],
                "boxes": [tuple(r) for r in conn.execute("SELECT c.done, c.text FROM checklist c JOIN sections s USING (section_id) WHERE s.doc_id = ?", (d[0],))],
                "links": sorted(tuple(r) for r in conn.execute("SELECT l.url, l.label FROM links l JOIN sections s USING (section_id) WHERE s.doc_id = ?", (d[0],))),
                "words": re.findall(r"\w+", re.sub(r"\[image:.*?\]", "", " ".join(s[5] for s in secs)))}
        return out
    finally:
        conn.close()


db = HubDB(ROOT / "hub.db")
store = NoteStore(ROOT / "hub-notes", ZoneInfo("Europe/London"))
pub = Publisher(db, store, hub)
store.on_change = pub.notes_changed
pub.publish()
cfg = config.load()
ix = indexer.Indexer(cfg)
ix.sync()
before = look()
ok([s[1] for s in before["Daily 11/30/26"]["sections"]] == ["", "Sam 1:1", "Design review", "Scope", "Wrap up"],
   "Note Station's sections", before["Daily 11/30/26"]["sections"])

# the move
importer.run(notes, store.root, log=lambda *_: None)
db.update_settings({"index_notes": True, "index_note_station": False})
pub.publish()
ix.sync()
after = look()
ok(set(after) == set(before), "the same documents, attachments included", sorted(after))
for title, was in before.items():
    for what in was:
        if what == "files":
            names = lambda fs: sorted((t, m) for _, t, m in fs)
            ok(names(after[title][what]) == names(was[what]), f"{title}: the same files", after[title][what])
        else:
            ok(after[title][what] == was[what], f"{title}: the same {what}", (was[what], after[title][what]))

# the picture: shown by id, readable by the enricher, and its text joins the section that shows it
conn = notes_repo.connect(cfg.data_dir / "notes.db")
note_id, atts = conn.execute("SELECT doc_id, attachments FROM documents WHERE title = 'Daily 11/30/26'").fetchone()
text = conn.execute("SELECT text FROM sections WHERE doc_id = ? AND heading = 'Scope'", (note_id,)).fetchone()[0]
conn.close()
pic = next(k for k, a in json.loads(atts).items() if a["type"] == "image")
ok(f"attachment_id={pic}]" in text, "the section names its picture", text)
ok((published / "blobs" / md5(PNG)).read_bytes() == PNG, "the picture is published for the enricher")
ok(core.image(note_id, pic, user=OWNER) == (PNG, "png"), "and can be opened")
ix._enrichment = ("e1", {"ocr": {md5(PNG): ("Quokka roadmap", {})}}, [])
ix._load_enrichment = lambda _id: ix._enrichment
ix._merge_enrichment("e1", None)
ok({k: t.strip() for k, t in ix.notes.ocr_texts().items()} == {f"{note_id}/scope~1": "Quokka roadmap"}, "text read before the move is reused",
   ix.notes.ocr_texts())
del ix._load_enrichment

found = lambda q: {h["title"] for h in core.search(q, user=OWNER)["results"]}
ok("Statement" in found("statement of work ledger") and "standup" in found("axolotl"), "attachments are found")
ok(ix.sync() in (True, False) and ix.sync() is False, "nothing more to do")

# a file added later is read without editing the note; deleting the note takes its attachments along
nid = note_id.removeprefix("hub:")
v = pub.notes_version
store.save_file(nid, "late.pdf", make_pdf("Narwhal budget"))
ok(pub.notes_version == v + 1, "an upload wakes the publisher")
pub.publish()
ix.sync()
ok(found("narwhal") == {"late"}, "the added PDF is found", found("narwhal"))
store.delete(nid)
pub.publish()
ix.sync()
ok(not found("narwhal") and not found("axolotl"), "a deleted note's attachments are gone")

# Markdown written by hand
full, secs = sources.note_sections("d", "intro `x_y`\n\n### Plan:\n- __Risks__\n* [X] **Ship** it\n```\n**not a heading**\n```\n"
                                   "![a](files/a%20b.png) and https://example.com/_x_/ _soon_\n\\- dash\n**Bold lead** then much longer plain text",
                                   {"f1": {"name": "a b.png"}})
ok([s.heading for s in secs] == ["", "Plan", "Risks", "Ship it"], "headings by hand", [s.heading for s in secs])
ok(full.startswith("intro x_y\n") and "- [x] Ship it" in full and "[image: a, attachment_id=f1] and https://example.com/_x_/ soon\n- dash" in full, "plain text", full)
ok(sources.note_sections("d", "", {})[1][0].section_id == "d/intro~1", "an empty note is still found by title")
print(f"ok: {checks} checks")
