"""Faster notes: gzip for the web app and API (not images, not /mcp), and a note list that re-reads only changed files."""
import gzip
import tempfile
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from notesearch.hub.notes import NoteStore
from notesearch.server import Compress

big = {"notes": [{"id": i, "title": "note " * 20} for i in range(200)]}
PNG = b"\x89PNG" + b"\x00" * 5000


async def mcp_stream(request):
    async def gen():
        yield b"data: one\n\n"
        yield b"data: two\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")

app = Starlette(routes=[Route("/api/v1/list", lambda r: JSONResponse(big)), Route("/api/v1/small", lambda r: JSONResponse({"ok": 1})),
                        Route("/img.png", lambda r: Response(PNG, media_type="image/png")),
                        Route("/mcp", lambda r: JSONResponse(big), methods=["GET", "POST"]), Route("/mcp/stream", mcp_stream)])
c = TestClient(Compress(app))
G = {"Accept-Encoding": "gzip"}
r = c.get("/api/v1/list", headers=G)
assert r.headers.get("content-encoding") == "gzip" and r.json() == big, r.headers
raw = len(c.get("/api/v1/list", headers={"Accept-Encoding": "identity"}).content)
print(f"list: {raw} bytes, {int(r.headers.get('content-length') or 0) or 'chunked'} compressed")
assert c.get("/api/v1/small", headers=G).headers.get("content-encoding") is None, "small responses aren't worth it"
assert c.get("/img.png", headers=G).headers.get("content-encoding") is None, "images are already packed"
assert c.get("/mcp", headers=G).headers.get("content-encoding") is None, "/mcp is left alone"
assert c.get("/mcp/stream", headers=G).text == "data: one\n\ndata: two\n\n"
assert c.get("/api/v1/list", headers={"Accept-Encoding": "identity"}).headers.get("content-encoding") is None, "only when the browser asks"

# the note list: parsed again only when a file changes; deleted notes drop out; new ones appear
root = Path(tempfile.mkdtemp())
store = NoteStore(root, ZoneInfo("UTC"))
ids = [store.create({"title": f"Note {i}", "body": f"line {i}\n" * 50})["id"] for i in range(30)]
reads = []
orig = store._read
store._read = lambda nid: (reads.append(nid), orig(nid))[1]
assert len(store.list()) == 30 and len(reads) == 30
reads.clear()
assert len(store.list()) == 30 and reads == [], "nothing changed: nothing re-read"
time.sleep(0.01)
store.update(ids[3], {"title": "Renamed", "base_modified": orig(ids[3])["modified"]})
reads.clear()
titles = {n["id"]: n["title"] for n in store.list()}
assert titles[ids[3]] == "Renamed" and reads == [ids[3]], reads
store.delete(ids[5])
new = store.create({"title": "Fresh", "body": "x"})["id"]
reads.clear()
listed = {n["id"] for n in store.list()}
assert ids[5] not in listed and new in listed and reads == [new], reads
print("ALL SPEED CHECKS PASSED")
