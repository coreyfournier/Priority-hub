"""Local end-to-end test: build a fake Note Station folder, run one indexer sync, call the server tools."""
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(sys.argv[1])
shutil.rmtree(ROOT, ignore_errors=True)
notes, data, published, local = ROOT / "notes", ROOT / "data", ROOT / "published", ROOT / "local"
for p in (notes, data, published, local):
    p.mkdir(parents=True)
os.environ.update(NOTES_DIR=str(notes), DATA_DIR=str(data), PUBLISHED_DIR=str(published), LOCAL_DIR=str(local),
                  OWNER_NAMES="Jordan Lee,Jordan", TZ="America/Chicago", MCP_TOKEN="x" * 40)
from notesearch.notestation import encode_name  # noqa: E402

U = "1000001"


def item(iid, category, parent, ctime, fields=None, metatext=None, binaries=None):
    folder = notes / f"{U}_{iid}"
    (folder / "version" / "text").mkdir(parents=True)
    (folder / "basic.json").write_text(json.dumps({"basic": {"category": category, "parent_id": parent, "ctime": ctime, "acl": {}}}))
    (folder / "git_info.json").write_text(json.dumps({"commit_cnt": 1}))
    (folder / "metatext.json").write_text(json.dumps({"metatext": metatext or {}}))
    for k, v in (fields or {}).items():
        (folder / "version" / "text" / encode_name(k)).write_text(json.dumps(v))
    for name, data_ in (binaries or {}).items():
        (folder / "metabinary").mkdir(exist_ok=True)
        (folder / "metabinary" / encode_name(name)).write_bytes(data_)
    return f"{U}_{iid}"


ROOTP = f"{U}_#00000000"
daily = item("NBDAILY", "notebook", ROOTP, 1700000000, {"title": "Daily Notes"})
eng = item("NBENG", "notebook", ROOTP, 1700000000, {"title": "Engineering - One On One"})
item("NBDEF", "notebook", ROOTP, 1700000000, {"title": "", "preset": True})
d1 = item("D1", "note", daily, 1796100000, {
    "title": "Daily 12/1/26",
    "content": "<div>PR to update the URL for MFE</div><div><input type=\"checkbox\" class=\"ns_checkbox\"> Follow up with Bailey on transfers</div>"
               "<div><b>Sam One one One</b></div><div>Talked about the billing service and release calendars.</div>"
               "<div><a href=\"https://contoso.atlassian.net/wiki/spaces/X/pages/1\">Release calendar spec</a></div>"
               "<div><b>Planning Retrospective&nbsp;</b></div><div>It seemed to go good. Taylor joined late.</div>"
               "<div><img ref=\"REF1\"></div>",
    "attachment": {"_att1": {"ext": "png", "md5": "abc123", "name": "shot.png", "ref": "REF1", "size": 10,
                             "thumb": "thumb_1024_abc123", "type": "image"}},
    "tag": ["SLA", "Nina Mendez"]},
    binaries={"abc123": b"\x89PNG full", "thumb_1024_abc123": b"\x89PNG thumb"})
j = item("J1", "note", eng, 1796000000, {
    "title": "Taylor",
    "content": "<div><b>Taylor One on One</b></div><div>IDP and Bitovi</div><div>Budgeted $150k for IDP.</div>"
               "<div>Taylor 15:01:19</div><div>Hi there</div><div>Jordan Lee 15:01:26</div><div>Hello</div>"})
item("J2", "note", daily, 1795000000, {"title": "Taylor 1:1", "content": "<div>Career growth talk.</div>"})
item("T1", "todo", ROOTP, 1796200000, metatext={"title": "Create script to update delinquent flag", "done": False,
                                                "note_id": d1, "comment": "", "due_date": -1})
item("TR", "note", ROOTP, 1796200000, {"title": "Deleted thing", "content": "<div>secret trash</div>", "recycle": True,
                                       "parent_id": daily})
item("EN", "note", daily, 1796200000, {"title": "Encrypted", "content": "zzz", "encrypt": True})

from notesearch import indexer as idx  # noqa: E402

ix = idx.Indexer(idx.config.load())
t = time.perf_counter()
print("first sync published:", ix.sync(), f"{time.perf_counter() - t:.2f}s")
print("second sync published (expect False):", ix.sync())

from notesearch import server as srv  # noqa: E402

def show(title, fn, *a, **k):
    print(f"\n===== {title}")
    try:
        r = fn(*a, **k)
        print(r if isinstance(r, str) else f"<{type(r).__name__} {len(r.data)} bytes>")
    except Exception as e:
        print("ERROR", type(e).__name__, e)

show("search alex", srv.search_notes, "alex")
show("person=Sam on 2026-12-01", srv.search_notes, "", person="Sam", on="2026-12-01")
show("typo jasen", srv.search_notes, "jasen")
show("kind one_on_one", srv.search_notes, "", kind="one_on_one")
show("trash should not match", srv.search_notes, "secret trash")
show("phrase", srv.search_notes, '"release calendars"')
show("bad syntax", srv.search_notes, 'risk AND (')
show("get_note daily", srv.get_note, d1)
show("get_note section", srv.get_note, j, section_id=f"{j}/jason-one-on-one~1")
show("notes_on_date", srv.notes_on_date, "2026-12-01")
show("open_action_items", srv.open_action_items)
show("list_people", srv.list_people)
show("list_notebooks", srv.list_notebooks)
show("recent_notes", srv.recent_notes, 3)
show("get_image thumb", srv.get_image, d1, "_att1")
show("get_image full", srv.get_image, d1, "_att1", full_size=True)

# change a note and rename a notebook, then sync again
(notes / d1 / "version" / "text" / encode_name("content")).write_text(json.dumps("<div><b>Drew Kim 1:1</b></div><div>Transfers work.</div>"))
time.sleep(0.05)
(notes / d1 / "git_info.json").write_text(json.dumps({"commit_cnt": 2}))
(notes / daily / "version" / "text" / encode_name("title")).write_text(json.dumps("Daily Log"))
(notes / daily / "git_info.json").write_text(json.dumps({"commit_cnt": 2}))
print("\nthird sync published:", ix.sync())
time.sleep(2.1)
show("after edit: search omar", srv.search_notes, "omar")
show("after edit: notebook renamed", srv.search_notes, "", notebook="Daily Log")
show("list_people after edit", srv.list_people)
