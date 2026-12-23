"""REST API (JSON, read-only) and the search web UI, served next to /mcp by notesearch.server.

GET /api/v1                                   this list of endpoints
GET /api/v1/status                            snapshot id and counts
GET /api/v1/search?q=&person=&on=&after=&before=&notebook=&kind=&thread=&facets=1&limit=&offset=
GET /api/v1/notes/recent?limit=&offset=
GET /api/v1/notes/{note_id}                   a whole note: text, sections, attachments, links, enrichment
GET /api/v1/notes/{note_id}/images/{attachment_id}?full=1
GET /api/v1/dates/{YYYY-MM-DD}                every note and section from one day
GET /api/v1/todos?days=&person=&after=&before=&notebook=&include_carried_over=&limit=
GET /api/v1/people?limit=
GET /api/v1/notebooks
GET /api/v1/sensitive                         documents the web UI blurs (may be sensitive), and ones you cleared
GET /api/v1/action-items?days=&owner=&note_id=   next steps extracted from meetings, with owners
GET /api/v1/modules                           the modules that run (code, ...): their menu entries and page scripts
GET /api/v1/repos                             code module: searchable repositories with aliases, project, version
GET /api/v1/code/search?q=&repo=&path=&language=&words=1&facets=1&limit=      code module
GET /api/v1/code/file?repo=&path=&start=&end=                                code module
GET /api/v1/catalog/{search|node|neighbors|impact|changes}?q=&id=&kind=&project=&depth=&...   catalog module
GET /api/v1/admin/{status|config|config/ollama|cloud|cloud/models}   enricher admin (forwarded; see ADMIN_ALLOWED)
GET /api/v1/hub/{admin|notes|...}               hub: connectors, sources, new notes (forwarded; see HUB_ALLOWED)
GET /api/v1/events                            live updates (Server-Sent Events): which part changed, never the data
GET /api/v1/version                           the page's version (a fingerprint of its files): open pages offer a reload

Errors are {"error": message} with status 400 (bad input), 404 (not found) or 503 (index not ready).

Every call is for one person (decided by notesearch.server.Auth, see notesearch/users.py) and sees only their data.
"""
import hashlib
import os
import re
from pathlib import Path

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import core, users
from . import modules as modules_mod
from .core import QueryError

UI_DIR = Path(__file__).parent / "ui"
IMAGE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
               "webp": "image/webp", "bmp": "image/bmp", "svg": "image/svg+xml"}


def _flag(value: str | None) -> bool:
    return (value or "").lower() in ("1", "true", "yes", "on")


def _int(value: str | None, name: str, default: int | None) -> int | None:
    if value in (None, ""):
        return default
    try:
        return int(value)
    except ValueError:
        raise QueryError(f"{name} must be a whole number, not {value!r}.")


def _json(fn):
    """Wrap a handler that returns data: JSON on success, {"error"} with the right status on QueryError."""
    def handler(request: Request):
        try:
            return JSONResponse(fn(request), headers={"Cache-Control": "no-store"})
        except QueryError as e:
            return JSONResponse({"error": str(e)}, e.status)
    return handler


def _u(request) -> int:
    """The person this request is for."""
    return users.from_scope(request.scope)


def _index(request):
    return {"endpoints": [line.strip() for line in __doc__.splitlines() if line.strip().startswith("GET ")]}


def _storage(request):
    if _u(request) != users.OWNER:
        raise QueryError("Only the admin can see storage.", 403)
    from . import storage
    from .config import load
    roots = {"Search snapshot (notes, sections, search index)": load().published_dir}
    if request.query_params.get("measure") == "1":
        return storage.measure(roots)
    return storage.last(roots) or {}


def _status(request):
    snap = core.snapshot()
    user = _u(request)
    with snap.notes() as db:
        return {"snapshot": snap.id, "user": user, **db.counts(user)}


def _search(request):
    p = request.query_params
    return core.search(p.get("q", ""), p.get("person") or None, p.get("on") or None, p.get("after") or None,
                       p.get("before") or None, p.get("notebook") or None, p.get("kind") or None,
                       _int(p.get("limit"), "limit", 20), _int(p.get("offset"), "offset", 0), user=_u(request),
                       thread=p.get("thread") or None, facets=_flag(p.get("facets")))


def _recent(request):
    p = request.query_params
    return {"notes": core.recent(_int(p.get("limit"), "limit", 20), _int(p.get("offset"), "offset", 0),
                                 user=_u(request))}


def _note(request):
    return core.note(request.path_params["note_id"], user=_u(request))


def _date(request):
    return core.notes_on(request.path_params["day"], user=_u(request))


def _todos(request):
    p = request.query_params
    return core.open_items(_int(p.get("days"), "days", None), p.get("person") or None, p.get("after") or None,
                           p.get("before") or None, p.get("notebook") or None, _flag(p.get("include_carried_over")),
                           _int(p.get("limit"), "limit", 200), user=_u(request))


def _sensitive(request):
    return core.sensitive(user=_u(request))


def _people(request):
    return {"people": core.people(_int(request.query_params.get("limit"), "limit", 500), user=_u(request))}


def _notebooks(request):
    return {"notebooks": core.notebooks(user=_u(request))}


def _action_items(request):
    p = request.query_params
    return core.action_items(_int(p.get("days"), "days", 30) if p.get("days") != "all" else None,
                             p.get("owner") or None, p.get("note_id") or None, user=_u(request))


def _link_candidates(request):
    return {"candidates": core.link_candidates(request.path_params["doc_id"], user=_u(request))}


def _collector_zip(request: Request):
    """The collector as a zip for another computer: only notesearch/collect (standard library) and a starter script
    pointing at this NAS's hub. The ingest token is not included; copy it from Admin."""
    import io
    import zipfile

    host = request.url.hostname or "localhost"
    # the address the other computer sends to: the one saved for the agents (the page passes it), or this page's
    hub = (request.query_params.get("hub") or "").rstrip("/")
    if not re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:\d{1,5})?", hub):
        hub = f"http://{host}:8767"
    tz = os.environ.get("TZ") or "UTC"
    tz = tz if re.fullmatch(r"[A-Za-z0-9_+\-/]{1,64}", tz) else "UTC"
    tasks = ("@echo off\r\n%s\r\ncd /d %%~dp0\r\npowershell -NoProfile -ExecutionPolicy Bypass -File notesearch\\collect\\install-tasks.ps1 "
             f"-Hub {hub} -TimeZone {tz}%s %%*\r\npause\r\n")
    pkg = Path(__file__).parent
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("notesearch-collector/notesearch/__init__.py", '"""NoteSearch (collector only)."""\n')
        shared = set()
        for f in sorted((pkg / "collect").glob("*.py")):
            # writestr with today's date: files in the image are stamped 1970, which zip can't store
            z.writestr(f"notesearch-collector/notesearch/collect/{f.name}", f.read_bytes())
            shared |= set(re.findall(r"^\s*from \.\. import ([\w, ]+)", f.read_text(encoding="utf-8"), re.M))
        for name in sorted({m.strip() for s in shared for m in s.split(",")}):  # notesearch modules the collector uses
            z.writestr(f"notesearch-collector/notesearch/{name}.py", (pkg / f"{name}.py").read_bytes())
        for f in sorted((pkg / "collect").glob("*.md")):
            z.writestr(f"notesearch-collector/{f.name}", f.read_bytes())
            z.writestr(f"notesearch-collector/notesearch/collect/{f.name}", f.read_bytes())  # where install-tasks.ps1 looks
        z.writestr("notesearch-collector/notesearch/collect/install-tasks.ps1",
                   (pkg / "collect" / "install-tasks.ps1").read_bytes())
        z.writestr("notesearch-collector/install-tasks.cmd", tasks % (
            "REM Runs the collector and the push agents (Teams, Zoom, artifacts) from Windows Task Scheduler.\r\n"
            "REM For some agents only: install-tasks.cmd -Agents teams", ""))
        z.writestr("notesearch-collector/update-prompts.cmd", tasks % (
            "REM New prompts for the agents already set up on this computer; nothing else changes.", " -PromptsOnly"))
        z.writestr("notesearch-collector/run-collector.cmd",
                   "@echo off\r\nREM NoteSearch collector. Put the token from Admin > Sources and connectors in\r\n"
                   "REM %USERPROFILE%\\.notesearch\\token, then run this file (or schedule it at log on).\r\n"
                   "cd /d %~dp0\r\n"
                   "set PY=py\r\nwhere py >nul 2>nul || set PY=python\r\n"  # no py launcher: python on PATH
                   f"%PY% -m notesearch.collect --hub {hub} --name work-pc --token-file "
                   "%USERPROFILE%\\.notesearch\\token\r\n")
        z.writestr("notesearch-collector/README.txt",
                   "NoteSearch collector\r\n====================\r\n"
                   "Needs Python 3.10 or later (https://www.python.org/downloads/ or the Microsoft Store). Nothing else\r\n"
                   "to install, except pywin32 for the Outlook desktop connector:  py -m pip install pywin32\r\n\r\n"
                   "1. In NoteSearch, Admin > Sources and connectors > Set up a collector on another computer: copy the\r\n"
                   "   token into %USERPROFILE%\\.notesearch\\token (a text file with only the token).\r\n"
                   "2. Double-click run-collector.cmd. Leave it running; it checks every minute.\r\n"
                   "3. Add connectors in Admin with \"runs on\" = work-pc.\r\n"
                   "To run it and the push agents by themselves (Windows Task Scheduler): double-click install-tasks.cmd.\r\n"
                   "Already set up, and the agents' instructions changed: double-click update-prompts.cmd.\r\n")
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": "attachment; filename=notesearch-collector.zip"})


def _image(request: Request):
    try:
        data, ext = core.image(request.path_params["note_id"], request.path_params["attachment_id"],
                               _flag(request.query_params.get("full")), user=_u(request))
    except QueryError as e:
        return JSONResponse({"error": str(e)}, e.status)
    return Response(data, media_type=IMAGE_TYPES.get(ext, "application/octet-stream"),
                    headers={"Cache-Control": "private, max-age=3600"})


# ---------------------------------------------------------------- admin: forwarded to the enricher's admin API
# The browser never sees ADMIN_TOKEN: the server adds it. Only these (method, path) pairs are forwarded.
ADMIN_ALLOWED = [
    ("GET", re.compile(r"status")),
    ("GET", re.compile(r"config")),
    ("PATCH", re.compile(r"config/enrichers/[a-z_]+")),
    ("GET", re.compile(r"config/ollama")),
    ("PATCH", re.compile(r"config/endpoints/[\w\-]+")),
    ("GET", re.compile(r"cloud")),
    ("PATCH", re.compile(r"cloud")),
    ("GET", re.compile(r"cloud/models")),
    ("GET", re.compile(r"cloud/monthly")),
    ("GET", re.compile(r"storage")),
    ("POST", re.compile(r"enrichers/[a-z_]+/reprocess")),
    ("GET", re.compile(r"config/wake")),
    ("PATCH", re.compile(r"config/wake")),
    ("POST", re.compile(r"wake")),
    ("GET", re.compile(r"broker/jobs")),
    ("DELETE", re.compile(r"broker/jobs/[0-9a-f]{32}")),
    ("POST", re.compile(r"broker/(clear|pause)")),
]


HUB_ALLOWED = [
    ("GET", re.compile(r"admin")),
    ("GET", re.compile(r"admin/storage")),
    ("GET", re.compile(r"admin/agents")),
    ("PATCH", re.compile(r"admin/settings")),
    ("GET", re.compile(r"mqtt")),
    ("PUT", re.compile(r"mqtt")),
    ("POST", re.compile(r"mqtt/test")),
    ("PUT", re.compile(r"admin/connectors/[a-z0-9\-]+")),
    ("DELETE", re.compile(r"admin/connectors/[a-z0-9\-]+")),
    ("POST", re.compile(r"admin/connectors/[a-z0-9\-]+/purge")),
    ("POST", re.compile(r"admin/connectors/[a-z0-9\-]+/run")),
    ("POST", re.compile(r"admin/agents/[a-z0-9\-]+/connector")),
    ("GET", re.compile(r"admin/items")),
    ("GET", re.compile(r"admin/ingest-token")),
    ("GET", re.compile(r"reviews(/requests|/mine|/prepare)?")),
    ("POST", re.compile(r"reviews(/summary|/reviewed)?")),
    ("GET", re.compile(r"reviews/[0-9a-f]{12}")),
    ("DELETE", re.compile(r"reviews/[0-9a-f]{12}")),
    ("POST", re.compile(r"reviews/[0-9a-f]{12}/(post|seen|check|rate|draft-reply|reply|verify|restore)")),
    ("PATCH", re.compile(r"reviews/[0-9a-f]{12}")),
    ("GET", re.compile(r"reviews/(unread|export)")),
    ("GET", re.compile(r"review-rules")),
    ("POST", re.compile(r"review-rules(/import)?")),
    ("PUT", re.compile(r"review-rules/[0-9a-f]{12}")),
    ("DELETE", re.compile(r"review-rules/[0-9a-f]{12}")),
    ("GET", re.compile(r"priorities(/context|/notes|/new)?")),
    ("POST", re.compile(r"priorities/notes")),
    ("DELETE", re.compile(r"priorities/notes/\d+")),
    ("GET", re.compile(r"me")),
    ("PATCH", re.compile(r"me")),
    ("GET", re.compile(r"day/\d{4}-\d\d-\d\d")),
    ("GET", re.compile(r"metrics/(day|week)/\d{4}-\d\d-\d\d")),
    ("PUT", re.compile(r"day/\d{4}-\d\d-\d\d/(section|link)")),
    ("GET", re.compile(r"day/\d{4}-\d\d-\d\d/digests")),
    ("POST", re.compile(r"day/\d{4}-\d\d-\d\d/digest")),
    ("GET", re.compile(r"next-steps")),
    ("POST", re.compile(r"links")),
    ("PUT", re.compile(r"sensitivity")),
    ("GET", re.compile(r"ask(/export|/[0-9a-f]{12})?")),
    ("POST", re.compile(r"ask(/[0-9a-f]{12}/rate)?")),
    ("GET", re.compile(r"documents(/[0-9a-f]{12}(/download/(md|txt|csv))?)?")),
    ("PATCH", re.compile(r"documents/[0-9a-f]{12}")),
    ("DELETE", re.compile(r"documents/[0-9a-f]{12}")),
    ("POST", re.compile(r"documents/[0-9a-f]{12}/restore")),
    ("POST", re.compile(r"priorities/(state|reorder|summary|notify-test)")),
    ("GET", re.compile(r"admin/repos")),
    ("PATCH", re.compile(r"admin/repos")),
    ("GET", re.compile(r"admin/orgs")),
    ("POST", re.compile(r"admin/orgs")),
    ("PATCH", re.compile(r"admin/orgs/[0-9]{1,9}")),
    ("PUT", re.compile(r"admin/orgs/[0-9]{1,9}/members/[0-9]{1,9}")),
    ("DELETE", re.compile(r"admin/orgs/[0-9]{1,9}/members/[0-9]{1,9}")),
    ("GET", re.compile(r"admin/users")),
    ("POST", re.compile(r"admin/users")),
    ("GET", re.compile(r"notes")),
    ("POST", re.compile(r"notes")),
    ("GET", re.compile(r"notes/n_\w+")),
    ("PUT", re.compile(r"notes/n_\w+")),
    ("DELETE", re.compile(r"notes/n_\w+")),
    ("GET", re.compile(r"notes/n_\w+/history(/[0-9.]+)?")),
    ("POST", re.compile(r"notes/n_\w+/files")),
    ("GET", re.compile(r"notes/n_\w+/files/[^/]+")),
    ("GET", re.compile(r"tokens")),
    ("POST", re.compile(r"tokens")),
    ("POST", re.compile(r"tokens/tk_[0-9a-f]{12}/revoke")),
    ("GET", re.compile(r"tokens/tk_[0-9a-f]{12}/changes")),
    ("GET", re.compile(r"changes")),
]
# What a request made with a person's access token may not reach through here (the web page's own business)
TOKEN_BLOCKED = {"tokens", "changes", "admin", "me"}


async def _forward(request: Request, url_env: str, allowed: list, what: str):
    """Forward an allow-listed call to an internal service, adding its admin token. The browser never sees it."""
    import httpx

    # the enricher's settings have their own token, so the hub's ADMIN_TOKEN can't change them
    token_env = "ENRICHER_ADMIN_TOKEN" if url_env == "ENRICHER_URL" else "ADMIN_TOKEN"
    url, token = os.environ.get(url_env, ""), os.environ.get(token_env, "")
    if not url or not token:
        return JSONResponse({"error": f"{what} is not configured ({url_env} and {token_env})"}, 503)
    path = request.path_params["path"]
    if not any(m == request.method and rx.fullmatch(path) for m, rx in allowed):
        return JSONResponse({"error": f"{request.method} {path} is not available here"}, 404)
    person_token = request.scope.get(users.TOKEN_KEY)  # a person's access token, when the request came with one
    if person_token is not None:
        # tokens are for agents and integrations: they never manage tokens or settings (so a token can't make itself
        # a stronger one), and change things only with the Edit permission
        if url_env != "HUB_URL" or path.split("/")[0] in TOKEN_BLOCKED:
            return JSONResponse({"error": "an access token can't manage tokens or settings; use the web page"}, 403)
        if request.method != "GET" and "write" not in person_token.get("permissions", []):
            return JSONResponse({"error": f"the token '{person_token.get('name', '')}' may only read"}, 403)
    headers = {**users.headers(_u(request), token),  # the service trusts X-User-Id only with this token
               "Content-Type": request.headers.get("content-type", "application/json"),
               "X-Via": "api" if person_token is not None else "web"}
    if person_token is not None and person_token.get("token_id"):
        headers["X-Token-Id"] = person_token["token_id"]  # so the change is traced to the token
    if request.headers.get("x-client-id"):  # the page that makes a change (its live updates skip that change)
        headers["X-Client-Id"] = request.headers["x-client-id"][:64]
    try:
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            resp = await client.request(request.method, f"{url.rstrip('/')}/{path}", content=await request.body(),
                                        params=dict(request.query_params), headers=headers)
    except httpx.HTTPError as e:
        return JSONResponse({"error": f"the {what} is not reachable ({type(e).__name__})"}, 502)
    keep = {k: v for k, v in resp.headers.items()
            if k.lower() in ("content-type", "cache-control", "content-security-policy", "x-content-type-options",
                          "content-disposition")}
    keep.setdefault("cache-control", "no-store")
    return Response(resp.content, resp.status_code, headers=keep)


async def _admin(request: Request):
    # the enricher's settings (models, endpoints, spending limits) are everyone's: the admin's to change. The owner
    # is the only admin until signing in arrives.
    if _u(request) != users.OWNER:
        return JSONResponse({"error": "only the admin can change AI models and endpoints"}, 403)
    return await _forward(request, "ENRICHER_URL", ADMIN_ALLOWED, "enricher")


async def _hub(request: Request):
    return await _forward(request, "HUB_URL", HUB_ALLOWED, "hub")


INDEX_CHECK_SECONDS = 5
EVENTS_PING_SECONDS = 20


async def _events(request: Request):
    """Live updates for an open page (Server-Sent Events): the hub's events for this person (what changed, never the
    data), and "index" when a new search snapshot is in use (Note Station notes added or changed). The page asks for
    the data itself, the usual way."""
    import asyncio
    import json
    import time

    import httpx

    user = _u(request)
    url, token = os.environ.get("HUB_URL", "").rstrip("/"), os.environ.get("ADMIN_TOKEN", "")
    queue: asyncio.Queue = asyncio.Queue(100)

    def offer(data: str):
        try:
            queue.put_nowait(data)
        except asyncio.QueueFull:
            pass

    async def from_hub():
        if not url or not token:
            return
        wait = 2
        while True:
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(10, read=None), trust_env=False) as client:
                    async with client.stream("GET", f"{url}/events", headers=users.headers(user, token)) as r:
                        if r.status_code != 200:
                            raise RuntimeError(f"hub events: {r.status_code}")
                        wait = 2
                        async for line in r.aiter_lines():
                            if line.startswith("data: ") and '"topic"' in line:
                                offer(line[6:])
            except Exception:  # the hub restarting or not reachable: try again, a little later each time
                pass
            await asyncio.sleep(wait)
            wait = min(wait * 2, 60)

    async def index_changes():
        snap = await asyncio.to_thread(core.reader.current)  # (loading a new snapshot reads files)
        last = snap.id if snap else None  # the snapshot the page was loaded with
        while True:
            await asyncio.sleep(INDEX_CHECK_SECONDS)
            snap = await asyncio.to_thread(core.reader.current)
            now = snap.id if snap else None
            if now != last:
                last = now
                offer(json.dumps({"topic": "index", "origin": "", "at": round(time.time(), 3)}))

    async def body():
        tasks = [asyncio.create_task(from_hub()), asyncio.create_task(index_changes())]
        try:
            yield "retry: 5000\nevent: hello\ndata: {}\n\n"
            while True:
                try:
                    data = await asyncio.wait_for(queue.get(), EVENTS_PING_SECONDS)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield f"data: {data}\n\n"
        finally:
            for t in tasks:
                t.cancel()

    return StreamingResponse(body(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


import mimetypes
mimetypes.add_type("application/manifest+json", ".webmanifest")  # the app manifest (installing NoteSearch as an app)


def _module_script(m) -> Path | None:
    return m.package_dir / "ui" / m.ui_script if m.ui_script and m.package_dir else None


def ui_version() -> str:
    """A fingerprint of the page's own files (the modules' scripts included): it changes when a deploy changes the
    page, not with server-only changes."""
    digest = hashlib.sha256()
    paths = [UI_DIR / name for name in ("index.html", "app.js", "style.css", "sw.js")]
    paths += [p for p in map(_module_script, modules_mod.enabled()) if p]
    for path in paths:
        if path.exists():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def _modules(request):
    """The modules that run, for the web UI: their menu entries and scripts."""
    return {"modules": [m.describe() for m in modules_mod.enabled()]}


async def _module_ui(request):
    """A module's page script (modules/<id>.js), from its package."""
    m = modules_mod.get(request.path_params["module_id"])
    path = _module_script(m) if m else None
    if not path or not path.is_file():
        return JSONResponse({"error": "no such module script"}, 404)
    return FileResponse(path, media_type="text/javascript", headers={"Cache-Control": "no-cache"})


UI_VERSION = ui_version()


class UIFiles(StaticFiles):
    """The UI's static files, rechecked on every load (cheap with ETags) so a new version shows up right away."""

    def file_response(self, full_path, *args, **kwargs):
        response = super().file_response(full_path, *args, **kwargs)
        # vendor/ (the visual editor) only changes with a deploy; the page's own files are rechecked on every load
        response.headers["Cache-Control"] = "public, max-age=86400" if "vendor" in Path(full_path).parts else "no-cache"
        return response


def routes() -> list:
    api = [
        Route("/", _json(_index)),
        Route("/status", _json(_status)),
        Route("/storage", _json(_storage)),
        Route("/search", _json(_search)),
        Route("/notes/recent", _json(_recent)),
        Route("/notes/{note_id}", _json(_note)),
        Route("/notes/{note_id}/images/{attachment_id}", _image),
        Route("/dates/{day}", _json(_date)),
        Route("/todos", _json(_todos)),
        Route("/people", _json(_people)),
        Route("/sensitive", _json(_sensitive)),
        Route("/notebooks", _json(_notebooks)),
        Route("/action-items", _json(_action_items)),
        Route("/transcripts/{doc_id}/candidates", _json(_link_candidates)),
        Route("/modules", _json(_modules)),
        Route("/collector.zip", _collector_zip),
        Route("/admin/{path:path}", _admin, methods=["GET", "PATCH", "POST"]),
        Route("/events", _events),
        Route("/version", _json(lambda request: {"ui": UI_VERSION})),
        Route("/hub/{path:path}", _hub, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
    ]
    server = modules_mod.ServerContext(request_user=_u, json=_json, int=_int, flag=_flag)
    for m in modules_mod.enabled():
        api.extend(m.rest_routes(server))
    return [Route("/api/v1", _json(_index)),  # without the trailing slash, which the mount below does not match
            Mount("/api/v1", routes=api), Route("/modules/{module_id}.js", _module_ui),
            Mount("/", app=UIFiles(directory=UI_DIR, html=True), name="ui")]
