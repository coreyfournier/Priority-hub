"""PDF documents: their text is searchable, one section per page. No OCR, so a scanned PDF (no text) is left out.

1. pdftext: each page's text; a page with no text is empty; a password-protected or damaged file is refused.
2. The folder collector: a PDF in the folder is sent as a "document" with "## Page N" sections; a scan is skipped.
3. The indexer: a PDF attached to a note becomes a document of its own (<note>#att:<attachment>), found by search,
   and notes indexed before PDFs were read are read again once.
"""
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(tempfile.mkdtemp())
notes, data, published, local = (ROOT / n for n in ("notes", "data", "published", "local"))
for p in (notes, data, published, local):
    p.mkdir(parents=True)
os.environ.update(NOTES_DIR=str(notes), DATA_DIR=str(data), PUBLISHED_DIR=str(published), LOCAL_DIR=str(local),
                  HUB_DIR=str(ROOT / "hub"), OWNER_NAMES="Jordan Lee", TZ="Europe/London", MCP_TOKEN="x" * 40,
                  NOTE_STATION_USERS="")

from notesearch import config, core, indexer, pdftext, sources  # noqa: E402
from notesearch.collect import folder  # noqa: E402
from notesearch.notestation import encode_name  # noqa: E402
from notesearch.repos import notes as notes_repo  # noqa: E402
from notesearch.users import OWNER  # noqa: E402

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


def make_pdf(pages: list[str]) -> bytes:
    """A small, valid PDF: one line of Helvetica text per page ("" makes a page with no text, like a scan)."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for text in pages:
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET" if text else ""
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
                    f"/Contents {len(objs)} 0 R >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offsets = b"%PDF-1.4\n", []
    for n, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


# ------------------------------------------------------------------ 1. pdftext

contract = make_pdf(["Statement of work for the ledger migration", "Payment terms net 45 days", ""])
got = pdftext.pages(contract)
ok(len(got) == 3 and "ledger migration" in got[0] and "net 45" in got[1] and got[2] == "", "each page's text", got)
md = pdftext.to_markdown(got)
ok(md.startswith("## Page 1\n") and "## Page 2\n" in md and "Page 3" not in md, "a section per page with text", md)
ok(pdftext.to_markdown(pdftext.pages(make_pdf(["", ""]))) == "", "a scan (no text) gives nothing")
ok(pdftext.to_markdown(["# Not a heading\nplain"]) == "## Page 1\n\n # Not a heading\nplain",
   "a line starting with # in the PDF doesn't start a section")
for bad, why in [(b"not a pdf at all", "unreadable"), (contract[:200], "unreadable")]:
    try:
        pdftext.pages(bad)
        ok(False, f"{why} refused")
    except pdftext.PdfError as e:
        ok(why in str(e), f"a damaged file is refused ({e})")
_, sections = sources.sections_for({"doc_id": "d", "kind": "document", "format": "markdown", "body": md})
ok([s.heading for s in sections] == ["Page 1", "Page 2"] and "net 45" in sections[1].text, "search sections by page",
   [(s.heading, s.text) for s in sections])

# ------------------------------------------------------------------ 2. the folder collector

src = ROOT / "folder"
src.mkdir()
(src / "2026-12-01 Statement of work.pdf").write_bytes(contract)
(src / "scan.pdf").write_bytes(make_pdf(["", ""]))
(src / "broken.pdf").write_bytes(b"%PDF-1.4 garbage")
(src / "standup.vtt").write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<v Sam Rivera>Morning</v>\n")
sent, logs, deleted = [], [], []
ctx = SimpleNamespace(settings={"path": str(src), "patterns": ["*.vtt", "*.pdf"], "kind": "transcript"}, state={},
                      emit=sent.append, log=logs.append, delete=deleted.extend)
folder.run(ctx)
by_id = {d["id"]: d for d in sent}
ok(sorted(by_id) == ["2026-12-01 Statement of work.pdf", "standup.vtt"], "the PDF with text and the transcript", by_id)
doc = by_id["2026-12-01 Statement of work.pdf"]
ok(doc["kind"] == "document" and doc["format"] == "markdown" and "## Page 2" in doc["body"],
   "a PDF is a document, whatever kind the folder's transcripts get", doc)
ok(doc["occurred"].startswith("2026-12-01") and doc["title"] == "2026 12 01 Statement of work", "date and title", doc)
ok(by_id["standup.vtt"]["kind"] == "transcript", "transcripts keep their kind")
ok(any("scan.pdf" in l and "no text" in l for l in logs) and any("broken.pdf" in l for l in logs), "skips are logged",
   logs)
sent.clear()
folder.run(ctx)
ok(sent == [], "unchanged files aren't sent again (the scan included)", sent)
ok("broken.pdf" not in ctx.state["files"], "a file that failed to read is tried again next time")

# ------------------------------------------------------------------ 3. the indexer: a PDF attached to a note

U = "1000001"


def item(iid, category, parent, ctime, fields=None, binaries=None):
    f = notes / f"{U}_{iid}"
    (f / "version" / "text").mkdir(parents=True, exist_ok=True)
    (f / "basic.json").write_text(json.dumps({"basic": {"category": category, "parent_id": parent, "ctime": ctime,
                                                        "acl": {}}}))
    (f / "git_info.json").write_text(json.dumps({"commit_cnt": 1}))
    (f / "metatext.json").write_text(json.dumps({"metatext": {}}))
    for k, v in (fields or {}).items():
        (f / "version" / "text" / encode_name(k)).write_text(json.dumps(v))
    for name, blob in (binaries or {}).items():
        (f / "metabinary").mkdir(exist_ok=True)
        (f / "metabinary" / encode_name(name)).write_bytes(blob)
    return f"{U}_{iid}"


ROOTP = f"{U}_#00000000"
nb = item("NB", "notebook", ROOTP, 1796000000, {"title": "Vendors"})
note = item("V1", "note", nb, 1796100000, {
    "title": "Vendor kickoff", "content": "<div>Kickoff with the vendor. Contract attached.</div>",
    "attachment": {"_a1": {"ext": "pdf", "md5": "pdf1", "name": "Statement of Work.PDF", "size": len(contract),
                           "type": "binary"},
                   "_a2": {"ext": "pdf", "md5": "pdf2", "name": "scanned.pdf", "size": 10, "type": "binary"}}},
    binaries={"pdf1": contract, "pdf2": make_pdf([""])})
cfg = config.load()
ix = indexer.Indexer(cfg)
ix.sync()
conn = notes_repo.connect(cfg.data_dir / "notes.db")
att_id = f"{note}{notes_repo.ATTACHED}_a1"
row = conn.execute("SELECT category, title, notebook FROM documents WHERE doc_id = ?", (att_id,)).fetchone()
ok(row is not None and tuple(row) == ("document", "Statement of Work", "Vendors"), "the PDF is a document of its own",
   row and tuple(row))
ok(conn.execute("SELECT count(*) FROM documents WHERE doc_id = ?", (f"{note}{notes_repo.ATTACHED}_a2",)).fetchone()[0]
   == 0, "a scanned PDF is left out")
heads = [r[0] for r in conn.execute("SELECT heading FROM sections WHERE doc_id = ? ORDER BY seq", (att_id,))]
ok(heads == ["Page 1", "Page 2"], "its sections are its pages", heads)
conn.close()
hits = core.search("net 45", user=OWNER)
ok(any(h["note_id"] == att_id for h in hits["results"]), "search finds what is inside the PDF",
   [(h["note_id"], h["title"]) for h in hits["results"]])

# a notes.db from before PDFs were read: the note is read again once, then not again
conn = notes_repo.connect(cfg.data_dir / "notes.db")
conn.execute("DELETE FROM documents WHERE doc_id = ?", (att_id,))
conn.execute("DELETE FROM meta WHERE key = 'attached_pdfs'")
conn.commit()
conn.close()
ok(ix.sync() is True, "the backfill runs")
conn = notes_repo.connect(cfg.data_dir / "notes.db")
ok(conn.execute("SELECT count(*) FROM documents WHERE doc_id = ?", (att_id,)).fetchone()[0] == 1,
   "the older note's PDF is indexed")
conn.close()
ok(ix.sync() is False, "and only once")

# the note's PDF removed: its document goes too
(notes / note / "version" / "text" / encode_name("attachment")).write_text(json.dumps({}))
(notes / note / "git_info.json").write_text(json.dumps({"commit_cnt": 2}))  # Note Station saved it
ix.sync()
conn = notes_repo.connect(cfg.data_dir / "notes.db")
ok(conn.execute("SELECT count(*) FROM documents WHERE doc_id LIKE ?", (f"{note}#att:%",)).fetchone()[0] == 0,
   "a removed attachment's document is removed", None)
conn.close()

print(f"ok: {checks} checks")
