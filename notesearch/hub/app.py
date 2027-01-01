"""Hub service: ingestion API for collectors, note store API, admin API, and the snapshot publisher.

Run: python -m notesearch.hub

Auth:
- /ingest/v1/*  'Authorization: Bearer <INGEST_TOKEN>' (collectors). The token is the owner's (user 1).
- everything else except /health: 'Authorization: Bearer <ADMIN_TOKEN>' (the main server adds it for the web UI),
  with X-User-Id: the person the call is for (see notesearch/users.py). Without it, the owner.
"""
import hashlib
import hmac
import html
import json
import logging
import os
import shutil
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import httpx

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from types import SimpleNamespace

from .. import config, users
from ..repos import sources_snapshot
from ..sources import IMAGE_EXTS, note_file_id
from ..users import OWNER, scoped_id
from .documents import Documents
from .documents import for_snapshot as documents_for_snapshot
from .priority import notes_for_snapshot as action_notes_for_snapshot
from .repositories import RepositoryList, check_connector_org, connector_org, open_repositories, pin_connector_orgs
from .. import access
from . import snapshots
from .. import modules as modules_mod
from ..modules import HubContext
from .events import Events, topic_of
from .notes import NoteError, NoteStore
from .ask import Ask
from .priority import Priorities
from .review import ReviewError, Reviews
from .store import CONNECTOR_TYPES, INT_RANGES, SYSTEM_SETTINGS, HubDB, clean_item
from .repos.hub import clean_sign_in
from .tokens import PERMISSIONS, Tokens

log = logging.getLogger("notesearch.hub")
PUBLISH_EVERY = 5          # seconds between checks for changes to publish
KEEP_SNAPSHOTS = 3
MAX_ITEMS_PER_POST = 500
DOCUMENT_TEXT = "full1"     # what a document's search text is made of: summary + full text (part of its signature)
TOKEN_KEY = "notesearch.token"  # ASGI scope: the access token a request (or the change it forwards) came through
VIA_KEY = "notesearch.via"      # and how: web, mcp, ingest or service
COLLECTOR_VERSION = "1"

def thread_of(item) -> str:
    """The conversation an item belongs to: its connector and Teams chat or channel id ('' for anything else).
    A chat is stored one item per day, so this is what joins its days for search; a file shared in the chat (a
    document with the chat's id in its metadata) joins them too, so searching the chat finds what is in its files."""
    if item["kind"] not in ("chat", "document"):
        return ""
    try:
        meta = json.loads(item["metadata"] or "{}")
    except ValueError:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    key = meta.get("chat_id") or meta.get("channel_id") or ""
    if item["kind"] == "document":
        return f"{item['connector']}:{key}" if key else ""
    if not key and "|" in (item["external_id"] or ""):
        key = item["external_id"].rsplit("|", 1)[0]  # "<chat id>|<day>", "<team id>/<channel id>|<day>"
    return f"{item['connector']}:{key}" if key else ""



class Publisher:
    """Writes a snapshot of everything that should be searched whenever something changed."""

    def __init__(self, db: HubDB, notes: NoteStore, out: Path, repositories: RepositoryList | None = None,
                 notes_for=None, modules=()):
        """modules: those that publish snapshots of their own (each one's hub_publish runs in this loop)."""
        self.db, self.notes, self.out, self.repositories = db, notes, out, repositories
        self.modules = list(modules)
        self.hub: HubContext | None = None  # the context the modules were started with
        self.notes_for = notes_for  # user -> their NoteStore; without it only the owner has notes (self.notes)
        self.notes_version = 0
        self.published = None
        self.wake = threading.Event()
        self._hashes: dict[str, tuple] = {}  # a note's file -> ((mtime_ns, size), md5)

    def _note_files(self, store, note_id: str) -> dict[str, dict]:
        """A note's files for the indexer: id -> name, type, ext, md5, size. Each is copied once to files/<md5> next to
        the snapshots, where the indexer reads pictures (for OCR and descriptions), PDFs and transcripts."""
        out = {}
        for p in store.files_of(note_id):
            try:
                st = p.stat()
                sig, hit = (st.st_mtime_ns, st.st_size), self._hashes.get(str(p))
                md5 = hit[1] if hit and hit[0] == sig else hashlib.md5(p.read_bytes(), usedforsecurity=False).hexdigest()
                self._hashes[str(p)] = (sig, md5)
                target = self.out / "files" / md5
                if not target.exists():
                    target.parent.mkdir(exist_ok=True)
                    os.chmod(target.parent, 0o755)
                    tmp = target.with_name(f".{md5}")
                    shutil.copyfile(p, tmp)
                    os.chmod(tmp, 0o644)
                    tmp.replace(target)
            except OSError:
                log.warning("could not publish a file of note %s", note_id)
                continue
            ext = p.suffix.lower().lstrip(".")
            out[note_file_id(p.name)] = {"name": p.name, "type": "image" if ext in IMAGE_EXTS else "binary", "ext": ext,
                                         "md5": md5, "size": st.st_size}
        return out

    def _prune_files(self, used: set[str]) -> None:
        """Files no note has any more go after a day (the indexer may still be reading the snapshot before)."""
        for p in (self.out / "files").glob("*"):
            try:
                if p.name not in used and time.time() - p.stat().st_mtime > 86400:
                    p.unlink()
            except OSError:
                pass

    def _publish_access(self):
        """access.json: organizations and their members, which the search server reads to know who sees what."""
        try:
            text = json.dumps(access.access_document(self.db), sort_keys=True)
            if text == getattr(self, "_access_text", None) and (self.out / access.ACCESS_FILE).exists():
                return
            self.out.mkdir(parents=True, exist_ok=True)
            tmp = self.out / f".{access.ACCESS_FILE}"
            tmp.write_text(text, encoding="utf-8")
            os.chmod(tmp, 0o644)
            tmp.replace(self.out / access.ACCESS_FILE)
            self._access_text = text
        except Exception:
            log.exception("publishing the access file failed")

    def notes_changed(self):
        self.notes_version += 1
        self.wake.set()

    def run(self):
        while True:
            key = (self.db.version, self.notes_version, self.repositories.catalog_version if self.repositories else 0)
            if key != self.published or not (self.out / "CURRENT").exists():
                try:
                    snap = self.publish()
                    self.published = key
                    log.info("published sources snapshot %s", snap)
                except Exception:
                    log.exception("publishing the sources snapshot failed")
            self._publish_access()
            for m in self.modules:
                try:
                    m.hub_publish(self.out)
                except Exception:
                    log.exception("module %s: publishing failed", m.id)
            self.wake.wait(PUBLISH_EVERY)
            self.wake.clear()

    def _notes_of(self, user: int):
        if self.notes_for:
            return self.notes_for(user)
        return self.notes if user == OWNER else None

    def _repo_note(self, metadata: str, cache: dict, user: int = OWNER):
        """(skip, annotation text, container) for an ingested item that belongs to a repository."""
        try:
            key = json.loads(metadata or "{}").get("repo")
        except ValueError:
            key = None
        if not key or not self.repositories:
            return False, "", None
        if (user, key) not in cache:
            cache[(user, key)] = self.repositories.annotation(key, user)
        a = cache[(user, key)]
        if not a or not a["searchable"]:
            return True, "", None  # allow-list: only repositories marked searchable
        bits = [f"Repository: {a['label']} ({a['full_name']})"]
        if a["project"]:
            bits.append(f"Project: {a['project']} {a['version']}".strip())
        if a["status"] != "active":
            bits.append(f"Status: {a['status']}")
        if a["aliases"]:
            bits.append("Also known as: " + ", ".join(a["aliases"]))
        if a["same_as"]:
            bits.append(f"Same project as: {a['same_as']}")
        if a["description"]:
            bits.append(a["description"])
        return False, " · ".join(bits), a["label"]

    def publish(self) -> str:
        snaps = self.out / "snapshots"
        snaps.mkdir(parents=True, exist_ok=True)
        snap_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        tmp = snaps / f".{snap_id}"
        tmp.mkdir()
        snap = sources_snapshot.SqliteSnapshotWriter(tmp / "sources.db")
        repo_cache, files_used = {}, set()
        for u in self.db.users():
            user = u["id"]
            settings = self.db.settings(user)
            connectors = {c["name"]: c["type"] for c in self.db.connectors(user)}
            indexed = {n for n in connectors if settings["index_connectors"].get(n, True)}
            for r in self.db.items_for_snapshot(indexed, user):
                skip, note, label = self._repo_note(r["metadata"], repo_cache, user)
                if skip:
                    continue  # its repository is not allowed for search
                body = r["body"]
                if note:
                    body += (f"<p>{html.escape(note)}</p>" if r["format"] == "html" else f"\n\n{note}")
                snap.add_doc(
                             (r["item_id"], user, r["connector"], connectors.get(r["connector"], ""), r["kind"],
                              r["title"], body, r["format"], r["url"], label or r["container"], r["people"],
                              r["occurred"], r["modified"],
                              r["hash"] + (f"|{hashlib.sha1(note.encode()).hexdigest()[:10]}" if note else ""),
                              thread_of(r)))
            store = self._notes_of(user)
            if store:
                for n in store.for_snapshot():
                    files = self._note_files(store, n["id"])
                    files_used |= {f["md5"] for f in files.values()}
                    tags, files = json.dumps(n["tags"] or []), json.dumps(files, sort_keys=True)
                    sig = f"{n['modified']:.3f}|{hashlib.sha1((tags + files).encode()).hexdigest()[:10]}"
                    snap.add_doc(
                                 (scoped_id(user, f"hub:{n['id']}"), user, "notes", "notes", "note", n["title"],
                                  n["body"], "markdown", "", n["notebook"], json.dumps([]), float(n["created"] or 0),
                                  float(n["modified"] or 0), sig, "", tags, files))
            for d in documents_for_snapshot(self.db, user):
                # the signature carries what the text is made of (DOCUMENT_TEXT), so the indexer reads every document
                # again when that changes, not only ones updated since
                snap.add_doc(
                             (scoped_id(user, f"doc:{d['id']}"), user, "documents", "documents", "ai_document",
                              d["title"], d["text"], "markdown", "", "Documents", json.dumps([]),
                              float(d["created"]), float(d["updated"]), f"{d['updated']:.3f}|{DOCUMENT_TEXT}"))
            for n in action_notes_for_snapshot(self.db, user):
                # a Focus note: what the person did about an item; titled with the item, so search shows which
                snap.add_doc(
                             (scoped_id(user, f"act:{n['id']}"), user, "focus", "focus", "action_note",
                              n["title"] or " ".join(n["text"].split())[:80], n["text"], "markdown", "", "Focus notes", json.dumps([]),
                              float(n["created"]), float(n["created"]), f"{n['created']:.3f}|1"))
        snap.add_link_overrides(self.db.link_overrides())
        snap.add_marks(self.db.sensitivity_marks())
        snap.add_settings({"note_station": "on" if self.db.settings()["index_note_station"] else "off"})
        snap.close()
        os.chmod(tmp / "sources.db", 0o644)
        os.chmod(tmp, 0o755)
        tmp.rename(snaps / snap_id)
        current = self.out / "CURRENT"
        new = self.out / ".CURRENT.tmp"
        new.write_text(snap_id)
        os.chmod(new, 0o644)
        new.replace(current)
        self._prune(snaps, snap_id)
        self._prune_files(files_used)
        return snap_id

    @staticmethod
    def _prune(snaps: Path, keep_id: str, keep: int = KEEP_SNAPSHOTS):
        snapshots.prune(snaps, keep_id, keep)


def send_notification(url: str, title: str, text: str, click: str = "") -> None:
    """A message to the notification webhook: ntfy (plain text with a title), or Teams/Slack-style {"text"}."""
    with httpx.Client(timeout=15, trust_env=False) as client:
        if "ntfy" in url:
            headers = {"Title": title.encode("utf-8").decode("latin-1", "ignore"), "Tags": "bell"}
            if click:
                headers["Click"] = click
            r = client.post(url, content=text.encode(), headers=headers)
        else:
            r = client.post(url, json={"text": f"{title}\n{text}"})
        r.raise_for_status()


FOCUS_SETTLE = 8  # seconds without another batch before new messages are checked, so one collector run is one alert


def settle(arrived: threading.Event, quiet: float = FOCUS_SETTLE, longest: float = 45) -> None:
    """Messages came in: wait until no more have for a moment (a collector sends several batches), but not for ever."""
    end = time.monotonic() + longest
    arrived.clear()
    while time.monotonic() < end and arrived.wait(quiet):
        arrived.clear()


def focus_watch(each, arrived: threading.Event | None = None, every: int = 300, start: float = 90) -> None:
    """When messages arrive (arrived), and every few minutes anyway (due dates, to-dos, next steps), for each person
    (each() gives (priorities, settings_fn) pairs): note new Focus items, and announce those in the chosen bands."""
    arrived = arrived or threading.Event()
    time.sleep(start)  # after start-up
    while True:
        for priorities, settings_fn in each():
            try:
                _focus_check(priorities, settings_fn)
            except Exception:
                log.exception("checking Focus for new items failed")
        if arrived.wait(every):
            settle(arrived)


ALERT_KINDS = {"chat": "a Teams chat", "email": "an email", "todo": "a to-do", "next_step": "a next step", "report": "a report",
               "ticket": "a ticket", "my_pr": "your pull request", "review_reply": "a PR comment"}


def _focus_check(priorities, settings_fn) -> None:
    def notify(items):
        url = settings_fn().get("notify_webhook", "")
        if not url:
            return
        top = items[:5]
        if settings_fn().get("focus_notify_details"):
            lines = [f"{i['band']} · {i['title'][:120]}" + (f" ({i['reasons'][0]})" if i.get("reasons") else "") for i in top]
        else:  # nothing from the messages themselves: the address may be a public service
            lines = [f"{i['band']} · {ALERT_KINDS.get(i.get('kind'), 'item')}" for i in top]
        more = f"\n…and {len(items) - 5} more" if len(items) > 5 else ""
        app_url = (settings_fn().get("agent_hub_url") or "").replace(":8767", ":8765")
        send_notification(url, f"{len(items)} new in Focus" if len(items) > 1 else f"New in Focus ({items[0]['band']})",
                          "\n".join(lines) + more, (app_url.rstrip("/") + "/#/focus") if app_url else "")
    priorities.check_new(notify)


def build_app(db: HubDB, notes: NoteStore, publisher: Publisher, admin_token: str, ingest_token: str,
              repositories: RepositoryList | None = None, reviews: Reviews | None = None,
              priorities: Priorities | None = None, ask: Ask | None = None, day=None, for_user=None,
              events: Events | None = None, mqtt=None, hub: HubContext | None = None) -> Starlette:
    """for_user(user) gives a person's services (notes, reviews, priorities, ask, day). Without it, the services
    passed in are the owner's and no one else has any (tests). events: where changes are announced to open pages.
    The modules are the publisher's (already started with hub, the context they were given)."""
    events = events or Events()
    from . import mqtt as mqtt_mod
    repositories = repositories or publisher.repositories
    modules = publisher.modules
    admin_expected = f"Bearer {admin_token}".encode()
    ingest_expected = f"Bearer {ingest_token}".encode() if ingest_token else None
    owner = SimpleNamespace(notes=notes, reviews=reviews, priorities=priorities, ask=ask, day=day,
                            documents=getattr(ask, "documents", None), memories=getattr(ask, "memory", None))
    nobody = SimpleNamespace(notes=None, reviews=None, priorities=None, ask=None, day=None)
    tokens = Tokens(db)

    def T(request) -> tuple[str, str]:
        """(token id, via) of this request: which access token the change came through ('' for none), and how."""
        return request.scope.get(TOKEN_KEY, ""), request.scope.get(VIA_KEY, "service")

    def logged(request, action: str, target: str = "", detail: str = "") -> None:
        """Record a change in the person's change log (append-only)."""
        token_id, via = T(request)
        try:
            tokens.log(U(request), token_id, via, action, target, detail)
        except Exception:
            log.exception("could not record %s in the change log", action)

    def U(request) -> int:
        """The person this request is for (set by auth below)."""
        return users.from_scope(request.scope)

    def S(request) -> SimpleNamespace:
        """That person's services."""
        if for_user:
            return for_user(U(request))
        return owner if U(request) == OWNER else nobody

    def is_admin(request) -> bool:
        return bool((db.user(U(request)) or {}).get("admin"))

    def err(message, status=400):
        return JSONResponse({"error": message}, status)

    async def body_json(request):
        try:
            return await request.json()
        except ValueError:
            raise ValueError("body must be JSON")

    # ------------------------------------------------------------ ingestion (collectors)

    async def ingest_config(request: Request):
        collector = request.query_params.get("collector", "")
        if not collector:
            return err("collector is required")
        user = U(request)
        db.seen_collector(collector, request.query_params.get("version", ""), request.query_params.get("platform", ""),
                          user, request.query_params.get("prompts", ""))
        connectors = db.config_for(collector, user)
        for c in connectors:
            if repositories and c["type"] in ("github", "azure_devops"):
                org = connector_org(db, c["name"], user)
                c["selected_repos"] = repositories.selected_repos(org, c["name"], user) if org is not None else []
            for m in modules:
                c.update(m.collector_config(c, user))
        return JSONResponse({"collector": collector, "connectors": connectors})

    async def ingest_agent_config(request: Request):
        """What the push agents read at the start of every run (so a change in Settings needs no new prompt): the Teams
        channels the Teams agent copies."""
        channels = [c.strip() for c in db.settings(U(request)).get("teams_channels") or [] if c.strip()]
        return JSONResponse({"teams_channels": channels})

    # ------------------------------------------------------------ the repository list (collectors, Admin page)

    async def ingest_repos(request: Request):
        try:
            body = await body_json(request)
            connector = body.get("connector") or ""
            if db.connector_type(connector, U(request)) not in ("github", "azure_devops"):
                return err("repositories come from github or azure_devops connectors", 404)
            repos = body.get("repos")
            if not isinstance(repos, list):
                return err("repos must be a list")
        except ValueError as e:
            return err(str(e))
        if not repositories:
            return err("there is no repository list", 503)
        org = connector_org(db, connector, U(request))
        if org is None:
            return err("this connector has no organization you are in: choose one in Settings, Connectors", 403)
        n = await run_in_threadpool(repositories.discovered, org, connector, U(request), repos)
        return JSONResponse({"repos": n})

    async def admin_repos(request: Request):
        user = U(request)
        if not repositories:
            return JSONResponse({"repos": []})
        scope = access.hub_scope(db, user)
        rows = await run_in_threadpool(repositories.repos_for, user)
        for org in {r["org"] for r in rows}:
            for m in modules:
                m.repo_details(org, [r for r in rows if r["org"] == org])
        for r in rows:
            r["mine"] = r.pop("connector_user") == user  # found by one of this person's connectors
            r["can_edit"] = scope.manages(r["org"])
        return JSONResponse({"repos": rows, "orgs": [{"id": o, "name": scope.org_names.get(o, ""),
                                                      "admin": scope.manages(o)} for o in scope.orgs]})

    async def admin_update_repos(request: Request):
        try:
            body = await body_json(request)
            if not repositories:
                return err("there is no repository list", 503)
            scope = access.hub_scope(db, U(request))
            org = body.get("org")
            if org is None:  # one organization's repositories: the one the person manages that has them all
                keys = body.get("keys") or []
                have = [o for o in scope.admin_of
                        if all(repositories.repo(k, o) for k in keys if isinstance(k, str))]
                org = have[0] if len(have) == 1 else None
            if not isinstance(org, int) or not scope.manages(org):
                return err("only an admin of the repositories' organization can change them", 403)
            repos = await run_in_threadpool(repositories.update, org, body.get("keys") or [], body.get("changes") or {})
        except ValueError as e:
            return err(str(e))
        publisher.wake.set()
        return JSONResponse({"repos": repos})

    # ------------------------------------------------------------ organizations (Settings > Organizations)

    orgs = db.repo("orgs")

    def org_view(org: int, scope) -> dict:
        o = orgs.org(org)
        return {**o, "members": orgs.members(org), "admin": scope.manages(org)}

    async def admin_orgs(request: Request):
        """The person's organizations (a hub admin: every one), each with its members."""
        scope = access.hub_scope(db, U(request))
        shown = [o["id"] for o in orgs.orgs()] if is_admin(request) else list(scope.orgs)
        return JSONResponse({"orgs": [org_view(o, scope) for o in shown], "hub_admin": is_admin(request)})

    async def admin_org_create(request: Request):
        if not is_admin(request):
            return err("only an admin can make organizations", 403)
        try:
            body = await body_json(request)
            o = orgs.create(body.get("name"))
            orgs.set_member(o["id"], U(request), "admin")
        except ValueError as e:
            return err(str(e))
        logged(request, "org.create", str(o["id"]), o["name"])
        publisher.wake.set()
        return JSONResponse(org_view(o["id"], access.hub_scope(db, U(request))), 201)

    def managed(request) -> tuple[int, object] | JSONResponse:
        org = int(request.path_params["org"])
        scope = access.hub_scope(db, U(request))
        if not orgs.org(org):
            return err("no such organization", 404)
        if not scope.manages(org):
            return err("only an admin of this organization can change it", 403)
        return org, scope

    async def admin_org_rename(request: Request):
        got = managed(request)
        if isinstance(got, JSONResponse):
            return got
        org, scope = got
        try:
            orgs.rename(org, (await body_json(request)).get("name"))
        except ValueError as e:
            return err(str(e))
        logged(request, "org.rename", str(org))
        publisher.wake.set()
        return JSONResponse(org_view(org, scope))

    async def admin_org_member(request: Request):
        got = managed(request)
        if isinstance(got, JSONResponse):
            return got
        org, scope = got
        user = int(request.path_params["user"])
        if not db.user(user):
            return err("no such person", 404)
        try:
            orgs.set_member(org, user, (await body_json(request)).get("role") or "member")
        except ValueError as e:
            return err(str(e))
        logged(request, "org.member", f"{org}:{user}")
        publisher.wake.set()
        return JSONResponse(org_view(org, scope))

    async def admin_org_member_remove(request: Request):
        got = managed(request)
        if isinstance(got, JSONResponse):
            return got
        org, scope = got
        user = int(request.path_params["user"])
        admins = [m["user"] for m in orgs.members(org) if m["role"] == "admin"]
        if admins == [user] and not is_admin(request):
            return err("an organization needs an admin: make someone else one first")
        if not orgs.remove_member(org, user):
            return err("not a member", 404)
        logged(request, "org.member.remove", f"{org}:{user}")
        publisher.wake.set()
        return JSONResponse(org_view(org, scope))

    async def admin_users(request: Request):
        """Everyone's names, for adding people to an organization (a hub admin or an organization admin). Sign-in
        e-mails only for a hub admin."""
        if is_admin(request):
            return JSONResponse({"users": db.users()})
        if not access.hub_scope(db, U(request)).admin_of:
            return err("only an admin can see everyone", 403)
        return JSONResponse({"users": [{k: v for k, v in u.items() if k != "sign_in"} for u in db.users()]})

    async def admin_user_create(request: Request):
        if not is_admin(request):
            return err("only an admin can add people", 403)
        try:
            body = await body_json(request)
            u = db.add_user(body.get("name"), body.get("sign_in") or "")
        except ValueError as e:
            return err(str(e))
        logged(request, "user.create", str(u["id"]), u["name"])
        return JSONResponse(u, 201)

    async def admin_user_update(request: Request):
        """A hub admin sets a person's name or sign-in e-mail ('' takes it away)."""
        if not is_admin(request):
            return err("only an admin can change people", 403)
        user = int(request.path_params["user"])
        if db.user(user) is None:
            return err("no such person", 404)
        try:
            body = await body_json(request)
            if "name" in body:
                db.rename_user(user, body["name"])
            if "sign_in" in body:
                db.set_sign_in(user, body["sign_in"])
                logged(request, "user.sign_in", str(user), "set" if body["sign_in"] else "removed")
        except ValueError as e:
            return err(str(e))
        return JSONResponse(db.user(user))

    async def sign_in(request: Request):
        """For the search server, when someone comes through the sign-in gate: the person whose sign-in e-mail it
        is. Someone new becomes a new person when the "signin_create_people" setting is on; else 404."""
        if request.scope.get(VIA_KEY) != "service":
            return err("not available here", 404)
        body = await body_json(request)
        try:
            email = clean_sign_in(body.get("email"))
        except ValueError as e:
            return err(str(e))
        if not email:
            return err("email is required")
        u = db.user_by_sign_in(email)
        if u:
            return JSONResponse({**u, "created": False})
        if not db.settings()["signin_create_people"]:
            return err("nobody signs in with that e-mail, and new people aren't added on sign-in", 404)
        name = str(body.get("name") or "").strip()[:80] or email.split("@")[0]
        try:
            u = db.add_user(name, email)
        except ValueError:  # signed in twice at once: the other request made them
            u = db.user_by_sign_in(email)
            if not u:
                raise
            return JSONResponse({**u, "created": False})
        try:
            tokens.log(u["id"], "", "signin", "user.create", str(u["id"]), "first sign-in")
        except Exception:
            log.exception("could not record the new person in the change log")
        log.info("person %d was added on their first sign-in", u["id"])
        return JSONResponse({**u, "created": True})

    async def ingest_items(request: Request):
        try:
            body = await body_json(request)
            connector = body.get("connector")
            if not db.connector_type(connector or "", U(request)):
                return err(f"unknown connector {connector!r}; create it on the Admin page first", 422)
            raw = body.get("items")
            if not isinstance(raw, list) or len(raw) > MAX_ITEMS_PER_POST:
                return err(f"items must be a list of at most {MAX_ITEMS_PER_POST}")
            items, rejected = [], []
            for i, r in enumerate(raw):
                try:
                    items.append(clean_item(r))
                except ValueError as e:
                    rejected.append({"index": i, "error": str(e)})
        except ValueError as e:
            return err(str(e))
        result = await run_in_threadpool(db.upsert, connector, items, U(request), T(request)[0])
        if result["added"] or result["updated"]:
            publisher.wake.set()
            events.publish(U(request), "items")
            events.arrived.set()  # focus_watch looks for something to tell you now, not at its next round
            focus = S(request).priorities
            if focus is not None:  # work out what the new messages say for Focus now, not when the list is opened
                threading.Thread(target=focus.warm, name="focus-signals", daemon=True).start()
            logged(request, "items.upsert", connector, f"{result['added']} added, {result['updated']} updated")
        return JSONResponse({**result, "rejected": rejected})

    async def ingest_delete(request: Request):
        try:
            body = await body_json(request)
        except ValueError as e:
            return err(str(e))
        ids = body.get("ids") or []
        if not db.connector_type(body.get("connector") or "", U(request)) or not isinstance(ids, list):
            return err("connector and ids are required")
        n = db.delete_items(body["connector"], [str(i) for i in ids], U(request))
        publisher.wake.set()
        if n:
            events.publish(U(request), "items")
            logged(request, "items.delete", body["connector"], f"{n} deleted")
        return JSONResponse({"deleted": n})

    async def ingest_status(request: Request):
        try:
            body = await body_json(request)
        except ValueError as e:
            return err(str(e))
        name = body.get("connector") or ""
        if not db.connector_type(name, U(request)):
            return err("unknown connector", 404)
        prompt = body.get("auth_prompt")
        db.set_status(name, str(body.get("collector") or "")[:40], body.get("ok"), str(body.get("message") or ""),
                      int(body.get("items_sent") or 0), prompt if isinstance(prompt, dict) else None, U(request))
        return JSONResponse({"ok": True})

    # ------------------------------------------------------------ admin

    def collector_status(user: int) -> tuple[str, list[dict]]:
        """The package version on offer, and each collector's: is it (and are its agents' prompts) up to date."""
        from .. import collector_package
        from . import agents as agent_docs
        current, found = collector_package.current_version(), agent_docs.load()
        out = []
        for c in db.collectors(user):
            st = collector_package.installed(c, found, current)
            out.append(st | {"summary": collector_package.describe(st)})
        return current, out

    async def admin_agents(request: Request):
        """The push agents' instructions (from the collector's *_AGENT.md), whether each one's connector exists, and a
        combined prompt that runs them all in one session."""
        from . import agents as agent_docs
        found = agent_docs.load()
        tz = os.environ.get("TZ") or "UTC"  # the time zone chat times are written in: the server's own
        channels = [c.strip() for c in db.settings(U(request)).get("teams_channels") or [] if c.strip()]
        for a in found:
            for k in ("intro", "setup", "running", "checking", "prompt"):
                a[k] = a[k].replace("{TIME_ZONE}", tz)
        conns = {c["name"]: c for c in db.connectors(U(request))}
        for a in found:
            c = conns.get(a["connector"] or "")
            a["connector_state"] = "missing" if not c else "ready" if c["type"] == "push" else "other type"
            a["items"], a["last_received"] = (c.get("items"), c.get("last_received")) if c else (0, None)
        # {HUB_URL} stays in the text: the page fills it with the saved address, or the one you're browsing on
        version, installs = collector_status(U(request))
        return JSONResponse({"agents": found, "combined": agent_docs.combined(found),
                             "package_version": version, "collectors": installs,
                             "hub_url": db.settings(U(request)).get("agent_hub_url") or "", "teams_channels": channels})

    async def admin_agent_connector(request: Request):
        """Make an agent's push connector (nothing to set: it only labels what the agent sends)."""
        from . import agents as agent_docs
        a = next((x for x in agent_docs.load() if x["id"] == request.path_params["agent"]), None)
        if not a or not a["connector"]:
            return err("no such agent", 404)
        existing = {c["name"]: c for c in db.connectors(U(request))}.get(a["connector"])
        if existing:
            if existing["type"] != "push":
                return err(f"a connector named {a['connector']} already exists with type {existing['type']}", 409)
            return JSONResponse({"connector": a["connector"], "created": False})
        try:
            db.save_connector(a["connector"], {"type": "push"}, U(request))
        except ValueError as e:
            return err(str(e))
        return JSONResponse({"connector": a["connector"], "created": True})

    async def admin_run_connector(request: Request):
        try:
            db.request_run(request.path_params["name"], U(request))
        except KeyError:
            return err("no such connector", 404)
        except ValueError as e:
            return err(str(e))
        return JSONResponse({"ok": True})

    async def admin_storage(request: Request):
        if not is_admin(request):
            return err("only an admin can see storage", 403)
        from .. import storage
        roots = {"Hub data (hub.db, code.db, new notes)": Path(os.environ.get("HUB_DATA_DIR", "/data")),
                 "Hub published (snapshots for the search server)": Path(os.environ.get("HUB_OUT_DIR", "/hub-published"))}
        if request.query_params.get("measure") == "1":
            return JSONResponse(await run_in_threadpool(storage.measure, roots))
        return JSONResponse(storage.last(roots) or {})

    async def admin_overview(request: Request):
        user = U(request)
        connectors = db.connectors(user)
        counts = repositories.repo_counts(user) if repositories else {}
        for c in connectors:
            if c["type"] in ("github", "azure_devops"):
                c["repos"] = counts.get(c["name"], {"found": 0, "chosen": 0})
        return JSONResponse({"settings": db.settings(user), "connectors": connectors, "collectors": [c | {"status": st} for c, st in zip(db.collectors(user), collector_status(user)[1])],
                             "orgs": db.repo("orgs").orgs_of(user),
                             "module_settings": [{"module": m.title, "key": s.key, "label": s.label, "min": s.minimum,
                                                  "max": s.maximum} for m in modules for s in m.settings],
                             "types": {k: {"label": v["label"], "settings": v["settings"], "secrets": v["secrets"], "push": bool(v.get("push"))}
                                       for k, v in CONNECTOR_TYPES.items()},
                             "notes": len(S(request).notes.list()), "snapshot": publisher.published is not None,
                             "ingest_enabled": bool(ingest_token) and user == OWNER,
                             "user": db.user(user), "system_settings": sorted(SYSTEM_SETTINGS),
                             # everyone's names, for the admin's spending by person
                             "users": db.users() if user == OWNER else [db.user(user)]})

    async def admin_settings(request: Request):
        try:
            changes = await body_json(request)
            from .policy import FEATURES, Policy
            for feature, (key, label) in FEATURES.items():  # a tool the policy doesn't allow can't be turned on
                if changes.get(key) is True:
                    ok, why = Policy(db).permitted(feature, U(request), {**db.settings(U(request)),
                                                                         **{k: v for k, v in changes.items()
                                                                            if k == "tool_policy"}})
                    if not ok:
                        return err(f"{label}: {why}", 403)
            settings = db.update_settings(changes, U(request))
        except ValueError as e:
            return err(str(e))
        publisher.wake.set()
        return JSONResponse({"settings": settings})

    async def admin_save_connector(request: Request):
        try:
            body = await body_json(request)
            check_connector_org(db, request.path_params["name"], body, U(request))
            c = db.save_connector(request.path_params["name"], body, U(request))
        except ValueError as e:
            return err(str(e))
        publisher.wake.set()
        return JSONResponse(c)

    async def admin_delete_connector(request: Request):
        name = request.path_params["name"]
        if not db.connector_type(name, U(request)):
            return err("unknown connector", 404)
        n = db.delete_connector(name, request.query_params.get("purge") == "1", U(request))
        publisher.wake.set()
        return JSONResponse({"deleted": name, "items_removed": n})

    async def admin_purge(request: Request):
        name = request.path_params["name"]
        if not db.connector_type(name, U(request)):
            return err("unknown connector", 404)
        n = db.purge(name, U(request))
        publisher.wake.set()
        return JSONResponse({"items_removed": n})

    async def admin_ingest_token(request: Request):
        """The collectors' token, for setting up a collector on another computer. It's the owner's: other people's
        collectors need tokens of their own, which come with signing in."""
        if U(request) != OWNER:
            return err("collectors for other people aren't available yet", 403)
        return JSONResponse({"token": ingest_token})

    async def admin_items(request: Request):
        try:
            limit = min(int(request.query_params.get("limit", 30)), 200)
        except ValueError:
            return err("limit must be a number")
        return JSONResponse({"items": db.recent_items(request.query_params.get("connector"), limit, U(request))})

    # ------------------------------------------------------------ notes

    def notes_call(fn):
        async def handler(request: Request):
            try:
                return await fn(request)
            except NoteError as e:
                return err(str(e), e.status)
            except ValueError as e:
                return err(str(e))
        return handler

    async def notes_list(request):
        return JSONResponse({"notes": await run_in_threadpool(S(request).notes.list)})

    # ------------------------------------------------------------ access tokens and the change log

    async def tokens_list(request):
        return JSONResponse({"tokens": tokens.list(U(request)), "permissions": PERMISSIONS})

    async def tokens_create(request):
        try:
            body = await body_json(request)
            t, secret = tokens.create(U(request), body.get("name"), body.get("permissions"),
                                      body.get("expires_days") or 0)
        except ValueError as e:
            return err(str(e))
        logged(request, "token.create", t["id"], f"{t['name']}: {', '.join(t['permissions'])}")
        return JSONResponse({**t, "token": secret}, 201)  # the only time the token is shown

    async def tokens_revoke(request):
        t = tokens.revoke(U(request), request.path_params["token_id"])
        if not t:
            return err("no such active token", 404)
        logged(request, "token.revoke", t["id"], t["name"])
        return JSONResponse(t)

    async def tokens_changes(request):
        tid = request.path_params.get("token_id")
        if tid is not None and not tokens.get(U(request), tid):
            return err("no such token", 404)
        try:
            limit = int(request.query_params.get("limit") or 100)
            before = float(request.query_params["before"]) if request.query_params.get("before") else None
        except ValueError:
            return err("limit and before must be numbers")
        return JSONResponse({"changes": tokens.changes(U(request), tid, limit, before), "names": tokens.names()})

    async def tokens_check(request):
        """For the search/MCP server (ADMIN_TOKEN): whose a token is and what it may do; 404 when it's no good."""
        body = await body_json(request)
        t = tokens.check(str(body.get("token") or ""))
        return JSONResponse(t) if t else err("unknown, revoked or expired token", 404)

    async def tokens_import(request):
        """For the search/MCP server (ADMIN_TOKEN): move a token from .env in, by its hash."""
        try:
            body = await body_json(request)
            t = tokens.import_hash(U(request), body.get("name") or "", body.get("hash") or "",
                                   body.get("permissions") or [], body.get("source") or "env")
        except ValueError as e:
            return err(str(e))
        return JSONResponse(t)

    # Writes from Claude come through the MCP server, which says so with X-Written-By: claude. They need the
    # person's "mcp_write_notes" setting, are limited per hour (so a runaway loop can't push your own versions out
    # of a note's history), and are marked in the history. Claude can't delete notes.
    claude_writes: dict[int, list[float]] = {}

    def claude_over_limit(request, settings) -> str:
        """Counts one change from Claude; the refusal when the person's hourly limit ("mcp_writes_per_hour",
        shared by notes, Focus and reviews) is reached, else ""."""
        now, limit = time.time(), settings["mcp_writes_per_hour"]
        recent = [t for t in claude_writes.get(U(request), []) if now - t < 3600]
        if len(recent) >= limit:
            return (f"Claude has made {len(recent)} changes in the last hour, the limit set in Settings › Sources "
                    f"({limit} an hour); try again later.")
        claude_writes[U(request)] = recent + [now]
        return ""

    def writer(request) -> str:
        if not request.headers.get("x-written-by"):
            return ""
        settings = db.settings(U(request))
        if not settings["mcp_write_notes"]:
            raise NoteError("Writing notes from Claude is turned off. Turn it on in Settings › Sources "
                            "(\"Let Claude write notes\").", 403)
        over = claude_over_limit(request, settings)
        if over:
            raise NoteError(over, 429)
        return "claude"

    async def notes_create(request):
        by = writer(request)
        n = await run_in_threadpool(S(request).notes.create, await body_json(request), by, T(request)[0])
        if n.get("existed"):
            return JSONResponse(n)  # sent again (see NoteStore.create): nothing new was made
        logged(request, "note.create", n["id"], n.get("title", ""))
        return JSONResponse(n, 201)

    async def notes_get(request):
        return JSONResponse(await run_in_threadpool(S(request).notes.get, request.path_params["note_id"]))

    async def notes_update(request):
        by = writer(request)
        n = await run_in_threadpool(S(request).notes.update, request.path_params["note_id"],
                                    await body_json(request), by, T(request)[0])
        logged(request, "note.update", n["id"], n.get("title", ""))
        return JSONResponse(n)

    async def notes_append(request):
        data = await body_json(request)
        by = writer(request)
        n = await run_in_threadpool(S(request).notes.append, request.path_params["note_id"],
                                    data.get("text"), data.get("heading") or "", by, T(request)[0])
        logged(request, "note.append", n["id"], data.get("heading") or "")
        return JSONResponse(n)

    async def notes_replace(request):
        data = await body_json(request)
        by = writer(request)
        n = await run_in_threadpool(S(request).notes.replace_text, request.path_params["note_id"],
                                    data.get("old_text"), data.get("new_text"), by, T(request)[0])
        logged(request, "note.replace", n["id"])
        return JSONResponse(n)

    async def notes_delete(request):
        if request.headers.get("x-written-by"):
            return err("Claude can't delete notes", 403)
        await run_in_threadpool(S(request).notes.delete, request.path_params["note_id"])
        logged(request, "note.delete", request.path_params["note_id"])
        return JSONResponse({"deleted": request.path_params["note_id"]})

    async def notes_history(request):
        versions = S(request).notes.history(request.path_params["note_id"])
        names = tokens.names()
        for v in versions:
            v["token_name"] = names.get(v.get("token") or "", "")
        return JSONResponse({"versions": versions})

    async def notes_version(request):
        return JSONResponse(S(request).notes.version(request.path_params["note_id"], request.path_params["version"]))

    async def notes_upload(request):
        writer(request)
        data = await request.body()
        name = await run_in_threadpool(S(request).notes.save_file, request.path_params["note_id"],
                                       request.query_params.get("name", ""), data)
        logged(request, "note.attach", request.path_params["note_id"], name)
        return JSONResponse({"name": name}, 201)

    async def notes_file(request):
        path = S(request).notes.file_path(request.path_params["note_id"], request.path_params["name"])
        return FileResponse(path, headers={"Cache-Control": "private, max-age=86400",
                                           "Content-Security-Policy": "default-src 'none'; img-src 'self'",
                                           "X-Content-Type-Options": "nosniff"})

    # ------------------------------------------------------------ PR reviews

    def review_call(fn):
        async def handler(request: Request):
            if S(request).reviews is None:
                return err("PR reviews are not configured", 503)
            try:
                return await fn(request)
            except (ReviewError, ValueError) as e:
                return err(str(e))
        return handler

    async def reviews_list(request):
        try:
            limit = max(1, min(500, int(request.query_params.get("limit") or 50)))
        except ValueError:
            limit = 50
        return JSONResponse({"reviews": S(request).reviews.list(limit), "settings": {k: db.settings(U(request))[k] for k in (
            "review_endpoint", "review_model", "planner_model", "watch_minutes", "notify_webhook",
            "review_sources", "coding_endpoint", "coding_model")}})

    async def reviews_mine(request):
        return JSONResponse(await run_in_threadpool(S(request).reviews.my_prs, request.query_params.get("refresh") == "1"))

    async def reviews_unread(request):
        return JSONResponse(S(request).reviews.unread())

    async def reviews_export(request):
        data = await run_in_threadpool(lambda: "".join(S(request).reviews.export()))
        return Response(data, media_type="application/x-ndjson",
                        headers={"Content-Disposition": "attachment; filename=pr-S(request).reviews.jsonl"})

    async def reviews_patch(request):
        b = await body_json(request)
        if not isinstance(b.get("watch"), bool):
            raise ReviewError("watch must be true or false")
        S(request).reviews.set_watch(request.path_params["review_id"], b["watch"])
        return JSONResponse(S(request).reviews.get(request.path_params["review_id"]))

    async def reviews_seen(request):
        S(request).reviews.mark_seen(request.path_params["review_id"])
        return JSONResponse({"ok": True})

    async def reviews_check(request):
        n = await run_in_threadpool(S(request).reviews.check, request.path_params["review_id"])
        return JSONResponse({"new": n})

    async def reviews_verify(request):
        await run_in_threadpool(S(request).reviews.verify_again, request.path_params["review_id"])
        return JSONResponse({"ok": True})

    async def reviews_restore(request):
        b = await body_json(request)
        return JSONResponse(await run_in_threadpool(S(request).reviews.restore, request.path_params["review_id"],
                                                    str(b.get("finding_id") or "")))

    async def reviews_delete(request):
        await run_in_threadpool(S(request).reviews.delete, request.path_params["review_id"])
        return JSONResponse({"ok": True})

    async def reviews_requests(request):
        return JSONResponse(await run_in_threadpool(S(request).reviews.review_requests, request.query_params.get("refresh") == "1"))

    async def reviews_rate(request):
        b = await body_json(request)
        return JSONResponse(S(request).reviews.rate(request.path_params["review_id"], str(b.get("finding_id") or ""),
                                         b.get("rating"), str(b.get("note") or "")))

    async def reviews_draft(request):
        b = await body_json(request)
        return JSONResponse(await run_in_threadpool(S(request).reviews.draft_reply, request.path_params["review_id"],
                                                    str(b.get("event_id") or "")))

    async def reviews_reply(request):
        b = await body_json(request)
        return JSONResponse(await run_in_threadpool(S(request).reviews.reply, request.path_params["review_id"],
                                                    str(b.get("event_id") or ""), b.get("text"),
                                                    str(b.get("drafted") or "")))

    # ---------------------------------------------------------------- Home Assistant over MQTT (hub/mqtt.py)

    def mqtt_view(user: int) -> dict:
        s = db.settings(user)
        name = (db.user(user) or {}).get("name", "")
        return {"settings": {k: s[v] for k, v in mqtt_mod.SETTING_OF.items()},
                "default_topic": mqtt_mod.default_topic(user, name),
                "password_set": "mqtt/password" in db.secrets.names(user, "mqtt/"),
                "vault": db.vault.state(), "status": mqtt.status(user) if mqtt else {"state": "off"}}

    async def mqtt_get(request):
        if request.headers.get("x-written-by"):
            return err("Home Assistant settings are not available to Claude", 403)
        return JSONResponse(mqtt_view(U(request)))

    async def mqtt_put(request):
        """A person's broker settings; the password goes into the vault and is never sent back."""
        if request.headers.get("x-written-by"):
            return err("Home Assistant settings are not available to Claude", 403)
        user = U(request)
        b = await body_json(request)
        try:
            values = mqtt_mod.check_settings({k: b[k] for k in mqtt_mod.SETTING_OF if k in b})
        except ValueError as e:
            return err(str(e))
        name = (db.user(user) or {}).get("name", "")
        topic = values["mqtt_base_topic"] or mqtt_mod.default_topic(user, name)
        others = mqtt.topics_in_use(except_user=user) if mqtt else {}
        if values["mqtt_host"] and topic in others:
            return err(f"the base topic {topic} is used by another person; choose another")
        password = b.get("password")
        if password is not None and not isinstance(password, str):
            return err("password must be text")
        try:
            if password:
                db.secrets.put(user, "mqtt/password", password)
            elif b.get("clear_password"):
                db.secrets.delete(user, "mqtt/password")
        except ValueError as e:  # the vault is locked
            return err(str(e), 409)
        db.update_settings(values, user)
        logged(request, "mqtt.settings", topic, "password changed" if password else "")
        if mqtt:
            threading.Thread(target=mqtt.reconcile, name="mqtt-reconcile", daemon=True).start()
        return JSONResponse(mqtt_view(user))

    async def mqtt_test(request):
        if request.headers.get("x-written-by"):
            return err("Home Assistant settings are not available to Claude", 403)
        if not mqtt:
            return err("MQTT is not running on this hub", 503)
        return JSONResponse(await run_in_threadpool(mqtt.test, U(request)))

    async def reviews_mark(request):
        """Marks a PR reviewed outside the hub. With "outcome", a review someone else did, recorded with its verdict and
        findings; from Claude (the MCP server's record_review) that needs "Let Claude write notes"."""
        b = await body_json(request)
        text = lambda k: b.get(k) if isinstance(b.get(k), str) else ""
        outcome = b.get("outcome")
        if outcome is not None:
            if not isinstance(outcome, dict):
                return err("outcome must be an object")
            refused = focus_writer(request, "mcp_write_notes", "Recording reviews from Claude is turned off. Turn on "
                                   "\"Let Claude write notes\" in Settings › Sources.")
            if refused:
                return refused
            outcome = {**outcome, "by": "Claude"} if request.headers.get("x-written-by") else outcome
        return JSONResponse(await run_in_threadpool(S(request).reviews.mark_reviewed, text("pr_url"), text("title"),
                                                    text("author"), text("repo"), outcome))

    async def reviews_start(request):
        b = await body_json(request)
        sources = b.get("sources")
        if sources is not None and not isinstance(sources, dict):
            raise ValueError("sources must be an object")
        model = b.get("model")
        if model is not None and model not in ("review", "coding"):
            raise ValueError("model must be review or coding")
        return JSONResponse(await run_in_threadpool(S(request).reviews.start, str(b.get("pr_url") or ""),
                                                    str(b.get("focus") or ""), sources, model), 201)

    async def reviews_prepare(request):
        return JSONResponse(await run_in_threadpool(S(request).reviews.prepare, request.query_params.get("pr_url") or ""))

    async def reviews_summary(request):
        b = await body_json(request)
        return JSONResponse(await run_in_threadpool(S(request).reviews.summarize, str(b.get("pr_url") or "")))

    async def reviews_get(request):
        return JSONResponse(S(request).reviews.get(request.path_params["review_id"]))

    async def reviews_post(request):
        b = await body_json(request)
        sel = b.get("selections") or []
        if not isinstance(sel, list):
            raise ReviewError("selections must be a list")
        return JSONResponse(await run_in_threadpool(S(request).reviews.post, request.path_params["review_id"], sel,
                                                    str(b.get("overall") or "")))

    async def rules_list(request):
        return JSONResponse({"rules": S(request).reviews.rules_public()})

    async def rules_import(request):
        import base64
        import binascii
        b = await body_json(request)
        try:
            data = base64.b64decode(str(b.get("data") or ""), validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("data must be the file in base64")
        return JSONResponse(await run_in_threadpool(S(request).reviews.import_skill, str(b.get("filename") or ""), data,
                                                    str(b.get("scope") or "")), 201)

    async def rules_create(request):
        return JSONResponse(S(request).reviews.save_rule(None, await body_json(request)), 201)

    async def rules_update(request):
        return JSONResponse(S(request).reviews.save_rule(request.path_params["rule_id"], await body_json(request)))

    async def rules_delete(request):
        S(request).reviews.delete_rule(request.path_params["rule_id"])
        return JSONResponse({"deleted": request.path_params["rule_id"]})

    # ------------------------------------------------------------ Focus (priorities)

    async def prio_list(request):
        if S(request).priorities is None:
            return err("Focus is not configured", 503)
        show = request.query_params.get("show", "open")
        if show not in ("open", "snoozed", "done", "all"):
            return err("show must be open, snoozed, done or all")
        q = request.query_params
        try:
            bands = {b for b in q.get("bands", "").split(",") if b in ("P1", "P2", "P3", "P4")} or None
            kinds = {k for k in q.get("kinds", "").split(",") if k in ("todo", "next_step", "message", "review", "ticket")} or None
            days = int(q["days"]) if q.get("days") else None
            limit = int(q["limit"]) if q.get("limit") else None
        except ValueError:
            return err("days and limit must be numbers")
        data = await run_in_threadpool(S(request).priorities.list, show, bands, days, kinds, limit)
        data["settings"] = {k: db.settings(U(request))[k] for k in ("priority_days", "priority_request_days", "vip_people",
                                                          "urgent_words", "priority_ai", "my_names", "report_watch",
                                                          "report_day_pct", "report_week_pct", "focus_notify")}
        data["settings"]["notify_webhook_set"] = bool(db.settings(U(request)).get("notify_webhook"))
        data["settings"]["my_names_effective"] = S(request).priorities.my_names()
        return JSONResponse(data)

    # ------------------------------------------------------------ Ask

    def ask_call(fn):
        async def handler(request: Request):
            if S(request).ask is None:
                return err("Ask is not configured", 503)
            try:
                return await fn(request)
            except ValueError as e:
                return err(str(e), 404 if "no such" in str(e) else 400)
        return handler

    async def ask_start(request):
        b = await body_json(request)
        mode, model = b.get("mode"), b.get("model")  # absent: a follow-up keeps its conversation's
        return JSONResponse(await run_in_threadpool(S(request).ask.start, str(b.get("question") or ""),
                                                    str(b.get("parent_id") or ""), str(b.get("review_id") or ""),
                                                    str(b.get("scope") or ""),
                                                    None if mode is None else str(mode),
                                                    None if model is None else str(model)), 201)

    async def ask_history(request):
        q = request.query_params
        try:
            limit, offset = min(int(q.get("limit") or 40), 100), max(int(q.get("offset") or 0), 0)
        except ValueError:
            return err("limit and offset must be numbers")
        rows, total = S(request).ask.history(limit=limit, review_id=q.get("review_id", ""), scope=q.get("scope", ""),
                                  q=q.get("q", ""), offset=offset, with_total=True)
        return JSONResponse({"asks": rows, "total": total,
                             "settings": {k: db.settings(U(request))[k] for k in
                                                               ("ask_model", "ask_max_steps")},
                             "modes": await run_in_threadpool(S(request).ask.modes),
                             # the GPU agent's model as a choice (None without one); asks the enricher, cached
                             "local": await run_in_threadpool(S(request).ask.local_model)})

    async def ask_thread(request):
        return JSONResponse({"thread": S(request).ask.thread(request.path_params["ask_id"])})

    async def ask_rate(request):
        b = await body_json(request)
        S(request).ask.rate(request.path_params["ask_id"], b.get("rating"), str(b.get("note") or ""))
        return JSONResponse({"ok": True})

    async def ask_approve(request):
        """The person approves or declines a tool call Ask is waiting on (an MCP tool that changes something)."""
        if request.headers.get("x-written-by"):
            return err("only you can approve Ask's tool calls, on the Ask page", 403)
        b = await body_json(request)
        if not isinstance(b.get("approve"), bool):
            return err("approve must be true or false")
        out = S(request).ask.approve(request.path_params["ask_id"], b["approve"])
        logged(request, "ask.approve" if b["approve"] else "ask.decline", request.path_params["ask_id"])
        return JSONResponse(out)

    # ------------------------------------------------------------ Ask tools: the policy, providers, sandbox, MCP

    async def tools_get(request):
        """Settings › Ask tools: what the person may turn on and has on, the search providers, the sandbox."""
        from .policy import Policy
        user, svc = U(request), S(request)
        models = getattr(svc, "models", None)
        sandbox = getattr(getattr(svc, "ask", None), "sandbox", None)
        s = db.settings(user)
        providers = await run_in_threadpool(models.search_providers) if models else {}
        sb = await run_in_threadpool(sandbox.status) if sandbox else {"available": False, "runners": []}
        admin = is_admin(request)
        return JSONResponse({
            "features": await run_in_threadpool(Policy(db).view, user), "providers": providers, "sandbox": sb,
            "settings": {k: s.get(k) for k in ("web_search_provider", "tool_policy", "code_timeout_seconds",
                                               "code_memory_mb", "code_max_output_kb", "code_runs_per_question",
                                               "mcp_max_connections", "mcp_max_tools", "mcp_call_timeout",
                                               "mcp_approval_minutes", "memory_max_entries", "memory_max_chars",
                                               "memory_prompt_chars")},
            "ranges": {k: list(v) for k, v in INT_RANGES.items() if k.startswith(("code_", "mcp_", "memory_"))},
            "admin": admin, "orgs": [{"id": o["id"], "name": o["name"]} for o in db.repo("orgs").orgs()] if admin else []})

    def mcp_call(fn):
        async def handler(request: Request):
            if request.headers.get("x-written-by"):
                return err("MCP connections are not available to Claude", 403)
            conns = getattr(getattr(S(request), "ask", None), "mcp", None)
            if conns is None:
                return err("MCP connections are not configured", 503)
            try:
                return await fn(request, conns)
            except ValueError as e:  # includes a locked vault
                return err(str(e), 404 if "no such" in str(e) else 400)
        return handler

    async def mcp_list(request, conns):
        return JSONResponse({"connections": await run_in_threadpool(conns.list)})

    async def mcp_add(request, conns):
        b = await body_json(request)
        c = await run_in_threadpool(conns.add, str(b.get("name") or ""), str(b.get("url") or ""),
                                    str(b.get("header") or "Authorization"), str(b.get("key") or ""),
                                    str(b.get("transport") or "http"))
        logged(request, "mcp.add", c["name"], c["url"])
        return JSONResponse(c, 201)

    async def mcp_update(request, conns):
        b = await body_json(request)
        c = await run_in_threadpool(conns.update, request.path_params["conn_id"], b)
        logged(request, "mcp.update", c["name"], ", ".join(sorted(k for k in b if k != "key"))
               + (" (key changed)" if b.get("key") else ""))
        return JSONResponse(c)

    async def mcp_refresh(request, conns):
        return JSONResponse(await run_in_threadpool(conns.refresh, request.path_params["conn_id"]))

    async def mcp_delete(request, conns):
        await run_in_threadpool(conns.delete, request.path_params["conn_id"])
        logged(request, "mcp.delete", request.path_params["conn_id"])
        return JSONResponse({"ok": True})

    # ------------------------------------------------------------ Memory (hub/memory.py)

    def mem_call(fn):
        async def handler(request: Request):
            mem = getattr(S(request), "memories", None)
            if mem is None:
                return err("memory is not configured", 503)
            try:
                return await fn(request, mem)
            except ValueError as e:
                return err(str(e), 404 if "no such" in str(e) else 403 if "turned off" in str(e)
                           or "isn't available" in str(e) else 400)
        return handler

    async def mem_list(request, mem):
        q = request.query_params
        try:
            limit = max(0, min(int(q.get("limit") or 0), 1000))
        except ValueError:
            return err("limit must be a number")
        return JSONResponse({"memories": await run_in_threadpool(mem.list, q.get("q", ""), limit),
                             "enabled": mem.enabled(), "why_off": mem.why_off(),
                             "limits": {k: db.settings(U(request)).get(k) for k in
                                        ("memory_max_entries", "memory_max_chars", "memory_prompt_chars")}})

    def mem_writer(request):
        """Memory changes from another assistant (X-Written-By, from the MCP server) count toward the hourly limit
        shared with note and Focus changes. An error response, or None."""
        if not request.headers.get("x-written-by"):
            return None
        over = claude_over_limit(request, db.settings(U(request)))
        return err(over, 429) if over else None

    async def mem_add(request, mem):
        body = await body_json(request)
        if (refused := mem_writer(request)) is not None:
            return refused
        via = "mcp" if request.headers.get("x-written-by") else "settings"
        m = await run_in_threadpool(mem.add, str(body.get("text") or ""), via)
        logged(request, "memory.add", m["id"], m["text"][:200])
        return JSONResponse(m)

    async def mem_update(request, mem):
        body = await body_json(request)
        if (refused := mem_writer(request)) is not None:
            return refused
        m = await run_in_threadpool(mem.update, request.path_params["memory_id"], str(body.get("text") or ""))
        logged(request, "memory.update", m["id"], m["text"][:200])
        return JSONResponse(m)

    async def mem_delete(request, mem):
        if (refused := mem_writer(request)) is not None:
            return refused
        m = await run_in_threadpool(mem.delete, request.path_params["memory_id"])
        logged(request, "memory.delete", m["id"], m["text"][:200])
        return JSONResponse({"ok": True, "deleted": m})

    # ------------------------------------------------------------ Documents (written by Ask)

    def doc_call(fn):
        async def handler(request: Request):
            docs = getattr(S(request), "documents", None)
            if docs is None:
                return err("documents are not configured", 503)
            try:
                return await fn(request, docs)
            except ValueError as e:
                return err(str(e), 404 if "no such" in str(e) else 400)
        return handler

    async def docs_list(request, docs):
        q = request.query_params
        try:
            limit, offset = min(int(q.get("limit") or 50), 200), max(int(q.get("offset") or 0), 0)
        except ValueError:
            return err("limit and offset must be numbers")
        return JSONResponse(await run_in_threadpool(docs.list, q.get("q", ""), limit, offset))

    async def docs_get(request, docs):
        v = request.query_params.get("version")
        if v is not None and not v.isdigit():
            return err("version must be a number")
        return JSONResponse(await run_in_threadpool(docs.get, request.path_params["doc_id"], int(v) if v else None))

    async def docs_rename(request, docs):
        b = await body_json(request)
        return JSONResponse(await run_in_threadpool(docs.rename, request.path_params["doc_id"], str(b.get("title") or "")))

    async def docs_restore(request, docs):
        b = await body_json(request)
        if not str(b.get("version") or "").isdigit():
            return err("version must be a number")
        return JSONResponse(await run_in_threadpool(docs.restore, request.path_params["doc_id"], int(b["version"])))

    async def docs_delete(request, docs):
        await run_in_threadpool(docs.delete, request.path_params["doc_id"])
        return JSONResponse({"ok": True})

    async def docs_download(request, docs):
        q = request.query_params
        table, v = q.get("table") or "1", q.get("version")
        if not table.isdigit() or (v is not None and not v.isdigit()):
            return err("table and version must be numbers")
        data, name, mime = await run_in_threadpool(docs.export, request.path_params["doc_id"],
                                                   request.path_params["fmt"], int(table), int(v) if v else None)
        quoted = urllib.parse.quote(name)
        # an attachment the browser saves and never shows or runs as a page
        return Response(data, headers={"Content-Type": mime, "Cache-Control": "no-store",
                                       "Content-Disposition": f"attachment; filename=\"{name}\"; filename*=UTF-8''{quoted}",
                                       "X-Content-Type-Options": "nosniff",
                                       "Content-Security-Policy": "default-src 'none'; sandbox"})

    async def docs_file(request, docs):
        """One file of a document: an image the page shows (PNG, JPEG, GIF, WebP) inline, anything else as a download.
        Never run as a page (nosniff, a CSP that allows nothing)."""
        f = await run_in_threadpool(docs.file, request.path_params["doc_id"], request.path_params["name"])
        quoted = urllib.parse.quote(f["name"])
        how = "inline" if f["shown"] else "attachment"
        return Response(f["data"], headers={"Content-Type": f["mime"] if f["shown"] else "application/octet-stream",
                                            "Cache-Control": "private, max-age=3600",
                                            "Content-Disposition": f"{how}; filename=\"{f['name']}\"; filename*=UTF-8''{quoted}",
                                            "X-Content-Type-Options": "nosniff",
                                            "Content-Security-Policy": "default-src 'none'; sandbox"})

    async def set_sensitivity(request):
        try:
            b = await body_json(request)
            db.set_sensitivity(str(b.get("doc_id") or ""), str(b.get("mark") or ""), U(request))
        except ValueError as e:
            return err(str(e))
        publisher.wake.set()
        return JSONResponse({"ok": True})

    async def ask_export(request):
        data = await run_in_threadpool(lambda: "".join(S(request).ask.export()))
        return Response(data, media_type="application/x-ndjson",
                        headers={"Content-Disposition": "attachment; filename=ask-history.jsonl"})

    async def set_link(request):
        try:
            b = await body_json(request)
            db.set_link(str(b.get("transcript_id") or ""), str(b.get("section_id") or ""), str(b.get("action") or ""),
                        U(request))
        except ValueError as e:
            return err(str(e))
        publisher.wake.set()
        return JSONResponse({"ok": True})

    async def next_steps(request):
        if S(request).priorities is None:
            return err("Focus is not configured", 503)
        q = request.query_params
        days = None if q.get("days") == "all" else int(q.get("days") or 30) if (q.get("days") or "30").isdigit() else 30
        return JSONResponse(await run_in_threadpool(S(request).priorities.next_steps, days, q.get("mine") == "1"))

    def focus_writer(request, setting="mcp_focus_actions",
                     off="Changing Focus items from Claude is turned off. Turn it on in Settings › Sources "
                         "(\"Let Claude change Focus items\")."):
        """Focus changes from Claude (X-Written-By, from the MCP server) need the person's "mcp_focus_actions"
        setting and count toward the same hourly limit as note changes. An error response, or None when allowed."""
        if not request.headers.get("x-written-by"):
            return None
        settings = db.settings(U(request))
        if not settings[setting]:
            return err(off, 403)
        over = claude_over_limit(request, settings)
        return err(over, 429) if over else None

    async def prio_state(request):
        if S(request).priorities is None:
            return err("Focus is not configured", 503)
        if (refused := focus_writer(request)) is not None:
            return refused
        try:
            b = await body_json(request)
            changes = b.get("changes") or {}
            if not isinstance(changes, dict):
                raise ValueError("changes must be an object")
            await run_in_threadpool(S(request).priorities.set_state, str(b.get("key") or ""), changes, str(b.get("title") or ""))
        except ValueError as e:
            return err(str(e))
        if request.headers.get("x-written-by"):
            logged(request, "focus.state", str(b.get("key") or ""), json.dumps(changes)[:300])
        return JSONResponse({"ok": True})

    async def prio_carry_over(request):
        """Keep what Focus knows about to-dos whose notes move (Note Station -> the Notes tab): step "record" before
        the move gives the entries; step "apply" after it, with them, moves each one's Focus state to the to-do's
        new key (notes matched through the import's .import-state.json in the person's note folder)."""
        p = S(request).priorities
        if p is None:
            return err("Focus is not configured", 503)
        if request.headers.get("x-written-by"):
            return err("carrying Focus over is not available to Claude", 403)
        try:
            b = await body_json(request)
            if b.get("step") == "record":
                return JSONResponse({"entries": await run_in_threadpool(p.carry_record)})
            if b.get("step") != "apply":
                raise ValueError('step must be "record" or "apply"')
            entries = b.get("entries")
            if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
                raise ValueError("entries must be the list step \"record\" gave")
            root = getattr(S(request).notes, "root", None)
            state_file = root / ".import-state.json" if root else None
            if not state_file or not state_file.exists():
                raise ValueError("no import in your note folder yet (.import-state.json): run the import first")
            imported = json.loads(state_file.read_text(encoding="utf-8"))
            note_map = {ns_id: scoped_id(U(request), f"hub:{v['note_id']}") for ns_id, v in imported.items()}
            result = await run_in_threadpool(p.carry_apply, entries, note_map, bool(b.get("dry_run")))
        except ValueError as e:
            return err(str(e))
        if not result["dry_run"]:
            logged(request, "focus.carry_over", "", json.dumps({"matched": result["matched"], **result["moved"]}))
        return JSONResponse(result)

    async def prio_notes(request):
        if S(request).priorities is None:
            return err("Focus is not configured", 503)
        q = request.query_params
        try:
            limit, offset = int(q.get("limit") or 100), int(q.get("offset") or 0)
        except ValueError:
            return err("limit and offset must be numbers")
        return JSONResponse(await run_in_threadpool(S(request).priorities.notes, q.get("key", ""), q.get("q", ""), limit, offset))

    async def prio_note_add(request):
        if S(request).priorities is None:
            return err("Focus is not configured", 503)
        if (refused := focus_writer(request)) is not None:
            return refused
        try:
            b = await body_json(request)
            note = await run_in_threadpool(S(request).priorities.add_note, str(b.get("key") or ""), str(b.get("text") or ""),
                                           str(b.get("title") or ""))
        except ValueError as e:
            return err(str(e))
        if request.headers.get("x-written-by"):
            logged(request, "focus.note", note["key"], note["text"][:200])
        return JSONResponse(note)

    async def prio_note_delete(request):
        if S(request).priorities is None:
            return err("Focus is not configured", 503)
        try:
            await run_in_threadpool(S(request).priorities.delete_note, int(request.path_params["note_id"]))
        except (KeyError, ValueError):
            return err("no such note", 404)
        return JSONResponse({"ok": True})

    # ------------------------------------------------------------ the Day page

    async def day_get(request):
        if S(request).day is None:
            return err("the Day page is not configured", 503)
        try:
            return JSONResponse(await run_in_threadpool(S(request).day.build, request.path_params["day"]))
        except ValueError:
            return err("day must be YYYY-MM-DD")

    async def metrics_get(request):
        m = getattr(S(request), "metrics", None)
        if m is None:
            return err("time metrics are not configured", 503)
        what, day = request.path_params["what"], request.path_params["day"]
        if what not in ("day", "week"):
            return err("metrics are by day or week", 404)
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            return err("day must be YYYY-MM-DD")
        if what == "day":
            return JSONResponse(await run_in_threadpool(m.day_summary, day) | {"settings": m.settings()})
        return JSONResponse(await run_in_threadpool(m.week, day))

    async def day_section(request):
        if S(request).day is None:
            return err("the Day page is not configured", 503)
        from .day import _Conflict
        try:
            b = await body_json(request)
            base = b.get("base_text")
            res = await run_in_threadpool(S(request).day.save_section, request.path_params["day"], str(b.get("key") or ""),
                                          str(b.get("heading") or ""), str(b.get("text") or ""),
                                          None if base is None else str(base))
        except _Conflict as e:
            return JSONResponse({"error": str(e), "current": e.current}, 409)
        except NoteError as e:
            return err(str(e), e.status)
        except ValueError:
            return err("day must be YYYY-MM-DD")
        return JSONResponse(res)

    async def day_link(request):
        if S(request).day is None:
            return err("the Day page is not configured", 503)
        try:
            b = await body_json(request)
            await run_in_threadpool(S(request).day.link, request.path_params["day"], str(b.get("item_id") or ""), str(b.get("target") or ""))
        except NoteError as e:
            return err(str(e), e.status)
        except ValueError:
            return err("day must be YYYY-MM-DD")
        return JSONResponse({"ok": True})

    async def digest_list(request):
        dg = getattr(S(request), "digests", None)
        if dg is None:
            return err("chat summaries are not configured", 503)
        try:
            return JSONResponse({"digests": await run_in_threadpool(dg.list, request.path_params["day"])})
        except ValueError:
            return err("day must be YYYY-MM-DD")

    async def digest_start(request):
        dg = getattr(S(request), "digests", None)
        if dg is None:
            return err("chat summaries are not configured", 503)
        try:
            b = await body_json(request)
            return JSONResponse(await run_in_threadpool(dg.start, request.path_params["day"], bool(b.get("fresh"))), 201)
        except ValueError:
            return err("day must be YYYY-MM-DD")

    async def prio_new(request):
        if S(request).priorities is None:
            return err("Focus is not configured", 503)
        try:
            since = float(request.query_params.get("since") or 0)
        except ValueError:
            return err("since must be a time (seconds)")
        s = db.settings(U(request))
        return JSONResponse({"items": await run_in_threadpool(S(request).priorities.new_since, since), "now": time.time(),
                             "notify": s["focus_notify"], "details": s["focus_notify_details"]})

    async def prio_notify_test(request):
        url = db.settings(U(request)).get("notify_webhook", "")
        if not url:
            return err("set the notification address first")
        try:
            await run_in_threadpool(send_notification, url, "Priority Hub", "Test: notifications from Focus reach you here.")
        except Exception as e:
            return err(f"sending failed: {e}", 502)
        return JSONResponse({"ok": True})

    async def me(request):
        return JSONResponse({"names": S(request).priorities.my_names() if S(request).priorities else [],
                             "display": db.settings(U(request))["display"], "user": db.user(U(request)),
                             "chat_gap_minutes": db.settings(U(request))["chat_gap_minutes"]})

    async def me_update(request):
        try:
            b = await body_json(request)
            if set(b) - {"name"}:
                raise ValueError("only name can change here")
            return JSONResponse({"user": db.rename_user(U(request), b.get("name", ""))})
        except ValueError as e:
            return err(str(e))

    async def prio_context(request):
        if S(request).priorities is None:
            return err("Focus is not configured", 503)
        try:
            return JSONResponse(await run_in_threadpool(S(request).priorities.context, request.query_params.get("key", "")))
        except KeyError:
            return err("no such chat or email", 404)

    async def prio_summary(request):
        if S(request).priorities is None:
            return err("Focus is not configured", 503)
        try:
            b = await body_json(request)
            return JSONResponse(await run_in_threadpool(S(request).priorities.summarize, str(b.get("key") or "")))
        except KeyError:
            return err("no such chat or email", 404)
        except ValueError as e:
            return err(str(e))
        except (RuntimeError, httpx.HTTPError) as e:
            return err(str(e), 503)

    async def prio_reorder(request):
        if S(request).priorities is None:
            return err("Focus is not configured", 503)
        try:
            b = await body_json(request)
            score = await run_in_threadpool(S(request).priorities.reorder, str(b.get("key") or ""), b.get("above"), b.get("below"))
        except ValueError as e:
            return err(str(e))
        return JSONResponse({"score": score})

    async def health(request):
        return JSONResponse({"status": "ok"})

    async def events_stream(request: Request):
        # what changed, for this person's open page (the server passes it on to the browser)
        return StreamingResponse(events.stream(U(request)), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    app = Starlette(routes=[
        Route("/health", health),
        Route("/events", events_stream, methods=["GET"]),
        Route("/ingest/v1/config", ingest_config),
        Route("/ingest/v1/agent-config", ingest_agent_config),
        Route("/ingest/v1/items", ingest_items, methods=["POST"]),
        Route("/ingest/v1/delete", ingest_delete, methods=["POST"]),
        Route("/ingest/v1/status", ingest_status, methods=["POST"]),
        Route("/ingest/v1/repos", ingest_repos, methods=["POST"]),
        Route("/admin/repos", admin_repos, methods=["GET"]),
        Route("/admin/repos", admin_update_repos, methods=["PATCH"]),
        Route("/admin", admin_overview),
        Route("/admin/settings", admin_settings, methods=["PATCH"]),
        Route("/admin/storage", admin_storage, methods=["GET"]),
        Route("/admin/agents", admin_agents, methods=["GET"]),
        Route("/admin/agents/{agent}/connector", admin_agent_connector, methods=["POST"]),
        Route("/admin/connectors/{name}", admin_save_connector, methods=["PUT"]),
        Route("/admin/connectors/{name}", admin_delete_connector, methods=["DELETE"]),
        Route("/admin/connectors/{name}/purge", admin_purge, methods=["POST"]),
        Route("/admin/connectors/{name}/run", admin_run_connector, methods=["POST"]),
        Route("/admin/items", admin_items),
        Route("/admin/orgs", admin_orgs, methods=["GET"]),
        Route("/admin/orgs", admin_org_create, methods=["POST"]),
        Route("/admin/orgs/{org:int}", admin_org_rename, methods=["PATCH"]),
        Route("/admin/orgs/{org:int}/members/{user:int}", admin_org_member, methods=["PUT"]),
        Route("/admin/orgs/{org:int}/members/{user:int}", admin_org_member_remove, methods=["DELETE"]),
        Route("/admin/users", admin_users, methods=["GET"]),
        Route("/admin/users", admin_user_create, methods=["POST"]),
        Route("/admin/users/{user:int}", admin_user_update, methods=["PATCH"]),
        Route("/sign-in", sign_in, methods=["POST"]),
        Route("/admin/ingest-token", admin_ingest_token),
        Route("/reviews", review_call(reviews_list), methods=["GET"]),
        Route("/reviews", review_call(reviews_start), methods=["POST"]),
        Route("/reviews/unread", review_call(reviews_unread), methods=["GET"]),
        Route("/reviews/mine", review_call(reviews_mine), methods=["GET"]),
        Route("/reviews/requests", review_call(reviews_requests), methods=["GET"]),
        Route("/reviews/reviewed", review_call(reviews_mark), methods=["POST"]),
        Route("/reviews/prepare", review_call(reviews_prepare), methods=["GET"]),
        Route("/reviews/summary", review_call(reviews_summary), methods=["POST"]),
        Route("/reviews/export", review_call(reviews_export), methods=["GET"]),
        Route("/reviews/{review_id}", review_call(reviews_get), methods=["GET"]),
        Route("/reviews/{review_id}", review_call(reviews_patch), methods=["PATCH"]),
        Route("/reviews/{review_id}", review_call(reviews_delete), methods=["DELETE"]),
        Route("/reviews/{review_id}/post", review_call(reviews_post), methods=["POST"]),
        Route("/reviews/{review_id}/seen", review_call(reviews_seen), methods=["POST"]),
        Route("/reviews/{review_id}/check", review_call(reviews_check), methods=["POST"]),
        Route("/reviews/{review_id}/rate", review_call(reviews_rate), methods=["POST"]),
        Route("/reviews/{review_id}/verify", review_call(reviews_verify), methods=["POST"]),
        Route("/reviews/{review_id}/restore", review_call(reviews_restore), methods=["POST"]),
        Route("/reviews/{review_id}/draft-reply", review_call(reviews_draft), methods=["POST"]),
        Route("/reviews/{review_id}/reply", review_call(reviews_reply), methods=["POST"]),
        Route("/mqtt", mqtt_get, methods=["GET"]),
        Route("/mqtt", mqtt_put, methods=["PUT"]),
        Route("/mqtt/test", mqtt_test, methods=["POST"]),
        Route("/review-rules", review_call(rules_list), methods=["GET"]),
        Route("/review-rules", review_call(rules_create), methods=["POST"]),
        Route("/review-rules/import", review_call(rules_import), methods=["POST"]),
        Route("/review-rules/{rule_id}", review_call(rules_update), methods=["PUT"]),
        Route("/review-rules/{rule_id}", review_call(rules_delete), methods=["DELETE"]),
        Route("/priorities", prio_list, methods=["GET"]),
        Route("/priorities/state", prio_state, methods=["POST"]),
        Route("/priorities/new", prio_new, methods=["GET"]),
        Route("/priorities/notify-test", prio_notify_test, methods=["POST"]),
        Route("/priorities/carry-over", prio_carry_over, methods=["POST"]),
        Route("/priorities/notes", prio_notes, methods=["GET"]),
        Route("/priorities/notes", prio_note_add, methods=["POST"]),
        Route("/priorities/notes/{note_id:int}", prio_note_delete, methods=["DELETE"]),
        Route("/priorities/reorder", prio_reorder, methods=["POST"]),
        Route("/priorities/context", prio_context, methods=["GET"]),
        Route("/me", me, methods=["GET"]),
        Route("/me", me_update, methods=["PATCH"]),
        Route("/day/{day}", day_get, methods=["GET"]),
        Route("/metrics/{what:str}/{day}", metrics_get, methods=["GET"]),
        Route("/day/{day}/section", day_section, methods=["PUT"]),
        Route("/day/{day}/link", day_link, methods=["PUT"]),
        Route("/day/{day}/digests", digest_list, methods=["GET"]),
        Route("/day/{day}/digest", digest_start, methods=["POST"]),
        Route("/priorities/summary", prio_summary, methods=["POST"]),
        Route("/next-steps", next_steps, methods=["GET"]),
        Route("/links", set_link, methods=["POST"]),
        Route("/sensitivity", set_sensitivity, methods=["PUT"]),
        Route("/ask", ask_call(ask_start), methods=["POST"]),
        Route("/ask", ask_call(ask_history), methods=["GET"]),
        Route("/ask/export", ask_call(ask_export), methods=["GET"]),
        Route("/ask/{ask_id}", ask_call(ask_thread), methods=["GET"]),
        Route("/ask/{ask_id}/rate", ask_call(ask_rate), methods=["POST"]),
        Route("/ask/{ask_id}/approve", ask_call(ask_approve), methods=["POST"]),
        Route("/tools", tools_get, methods=["GET"]),
        Route("/mcp", mcp_call(mcp_list), methods=["GET"]),
        Route("/mcp", mcp_call(mcp_add), methods=["POST"]),
        Route("/mcp/{conn_id}", mcp_call(mcp_update), methods=["PATCH"]),
        Route("/mcp/{conn_id}", mcp_call(mcp_delete), methods=["DELETE"]),
        Route("/mcp/{conn_id}/refresh", mcp_call(mcp_refresh), methods=["POST"]),
        Route("/memories", mem_call(mem_list), methods=["GET"]),
        Route("/memories", mem_call(mem_add), methods=["POST"]),
        Route("/memories/{memory_id}", mem_call(mem_update), methods=["PATCH"]),
        Route("/memories/{memory_id}", mem_call(mem_delete), methods=["DELETE"]),
        Route("/documents", doc_call(docs_list), methods=["GET"]),
        Route("/documents/{doc_id}", doc_call(docs_get), methods=["GET"]),
        Route("/documents/{doc_id}", doc_call(docs_rename), methods=["PATCH"]),
        Route("/documents/{doc_id}", doc_call(docs_delete), methods=["DELETE"]),
        Route("/documents/{doc_id}/restore", doc_call(docs_restore), methods=["POST"]),
        Route("/documents/{doc_id}/download/{fmt}", doc_call(docs_download), methods=["GET"]),
        Route("/documents/{doc_id}/files/{name}", doc_call(docs_file), methods=["GET"]),
        Route("/notes", notes_call(notes_list), methods=["GET"]),
        Route("/notes", notes_call(notes_create), methods=["POST"]),
        Route("/notes/{note_id}", notes_call(notes_get), methods=["GET"]),
        Route("/notes/{note_id}", notes_call(notes_update), methods=["PUT"]),
        Route("/notes/{note_id}", notes_call(notes_delete), methods=["DELETE"]),
        Route("/notes/{note_id}/append", notes_call(notes_append), methods=["POST"]),
        Route("/notes/{note_id}/replace", notes_call(notes_replace), methods=["POST"]),
        Route("/notes/{note_id}/history", notes_call(notes_history)),
        Route("/notes/{note_id}/history/{version}", notes_call(notes_version)),
        Route("/notes/{note_id}/files", notes_call(notes_upload), methods=["POST"]),
        Route("/notes/{note_id}/files/{name}", notes_call(notes_file)),
        Route("/tokens", tokens_list),
        Route("/tokens", tokens_create, methods=["POST"]),
        Route("/tokens/check", tokens_check, methods=["POST"]),
        Route("/tokens/import", tokens_import, methods=["POST"]),
        Route("/tokens/{token_id}/revoke", tokens_revoke, methods=["POST"]),
        Route("/tokens/{token_id}/changes", tokens_changes),
        Route("/changes", tokens_changes),
    ])
    # each module's routes (collectors under /ingest/, so they get the ingest token's check below)
    hub = hub or publisher.hub
    if hub is not None:
        hub.user_of, hub.body_json, hub.err = U, body_json, err
        for m in modules:
            app.router.routes.extend(m.hub_routes(hub))

    async def auth(scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/health":
            headers = dict(scope["headers"])
            given = headers.get(b"authorization", b"")
            token_id, via = "", "service"
            if scope["path"].startswith("/ingest/"):
                via = "ingest"
                ok = ingest_expected is not None and hmac.compare_digest(given, ingest_expected)
                user = OWNER  # INGEST_TOKEN (.env) is the owner's
                if not ok and given[:7].lower() == b"bearer ":  # a person's own token, if it may send items
                    t = tokens.check(given[7:].strip().decode("latin-1"))
                    if t and "ingest" in t["permissions"]:
                        ok, user, token_id = True, t["user"], t["token_id"]
            else:
                ok = hmac.compare_digest(given, admin_expected)
                raw = headers.get(users.HEADER.encode())
                user = users.parse(raw.decode("latin-1")) if raw is not None else OWNER
                # the internal services say which token (if any) a change came through, and how: trusted only with
                # ADMIN_TOKEN, like X-User-Id
                token_id = headers.get(b"x-token-id", b"").decode("latin-1")[:20]
                via = headers.get(b"x-via", b"service").decode("latin-1")[:10] or "service"
            if not ok:
                return await JSONResponse({"error": "unauthorized"}, 401)(scope, receive, send)
            if user is None or db.user(user) is None:
                return await JSONResponse({"error": "no such user"}, 403)(scope, receive, send)
            scope[users.SCOPE_KEY] = user
            scope[TOKEN_KEY], scope[VIA_KEY] = token_id, via
            topic = topic_of(scope["method"], scope["path"])
            if topic:  # a change: tell this person's open pages once it has worked
                status = []

                async def sent(message):
                    if message["type"] == "http.response.start":
                        status.append(message["status"])
                    await send(message)

                await app(scope, receive, sent)
                if status and status[0] < 400:
                    origin = headers.get(b"x-client-id", b"").decode("latin-1")
                    events.publish(user, topic, origin)
                return
        await app(scope, receive, send)

    auth.events = events
    auth.tokens = tokens
    return auth


def link_owner_sign_in(db, email: str) -> str:
    """SSO_ADMIN_EMAIL (.env): the e-mail the owner (person 1) signs in with, so the first sign-in can't make
    someone else the owner. Only fills it in while the owner has none: after that, Settings decides. Returns what was
    done, for the log ('' for nothing)."""
    try:
        email = clean_sign_in(email)
    except ValueError:
        return "SSO_ADMIN_EMAIL is not an e-mail address; left alone"
    owner = db.user(OWNER)
    if not email or not owner or owner.get("sign_in"):
        return ""
    other = db.user_by_sign_in(email)
    if other:
        return f"SSO_ADMIN_EMAIL already belongs to person {other['id']}; the owner's sign-in was left empty"
    db.set_sign_in(OWNER, email)
    return "the owner signs in with SSO_ADMIN_EMAIL"


def main() -> None:
    import uvicorn

    from .. import logs
    logs.setup("hub")
    cfg = config.load()
    admin_token = os.environ.get("ADMIN_TOKEN", "")
    ingest_token = os.environ.get("INGEST_TOKEN", "")
    if len(admin_token) < 32:
        raise SystemExit("ADMIN_TOKEN must be at least 32 characters")
    if ingest_token and len(ingest_token) < 32:
        raise SystemExit("INGEST_TOKEN must be at least 32 characters (or empty to turn ingestion off)")
    data = Path(os.environ.get("HUB_DATA_DIR", "/data"))
    out = Path(os.environ.get("HUB_OUT_DIR", "/hub-published"))
    db = HubDB(data / "hub.db")
    repositories = open_repositories(db, legacy=data / "code.db")  # code.db's list from before organizations
    if pinned := pin_connector_orgs(db):
        log.info("set the organization on %d source-control connectors from before it had to be chosen", pinned)
    if msg := link_owner_sign_in(db, os.environ.get("SSO_ADMIN_EMAIL", "")):
        log.info("%s", msg)
    events = Events()
    # model calls go to the enricher with LLM_TOKEN, which can do nothing else there
    llm_token = os.environ.get("LLM_TOKEN", "")
    if len(llm_token) < 32 or llm_token == admin_token:
        raise SystemExit("LLM_TOKEN must be at least 32 characters and differ from ADMIN_TOKEN")
    people = People(db, repositories, data, cfg, admin_token, events, llm_token=llm_token)
    modules = modules_mod.enabled()
    publisher = Publisher(db, None, out, repositories, notes_for=lambda user: people.get(user).notes, modules=modules)
    publisher.hub = start_modules(modules, data, db, repositories, publisher)
    people.publisher = publisher
    publisher.notes = people.get(OWNER).notes
    threading.Thread(target=publisher.run, name="publisher", daemon=True).start()
    from .. import backup  # a nightly consistent copy of hub.db: <data>/backups/hub-nightly.db
    # code.db is not copied: it holds only code (and its index), fetched again by the repositories' sync; the
    # repository list and its settings are in hub.db
    backup.schedule([data / "hub.db"], data / "backups", retired=["code"])
    log.info("hub started for %d user(s); ingestion %s", len(db.users()),
             "on" if ingest_token else "off (no INGEST_TOKEN)")
    for u in db.users():
        people.get(u["id"])  # starts each person's background work (watching PRs, reading reports)
    threading.Thread(target=focus_watch, args=(people.focus_pairs, events.arrived), name="focus-watch", daemon=True).start()
    from .mqtt import Bridges  # Home Assistant: each person's Focus to their own broker
    bridges = Bridges(db, lambda user: people.get(user).priorities, Tokens(db), events)
    threading.Thread(target=bridges.run, name="mqtt", daemon=True).start()
    o = people.get(OWNER)
    uvicorn.run(build_app(db, o.notes, publisher, admin_token, ingest_token, repositories, o.reviews, o.priorities,
                          o.ask, o.day,
                          for_user=people.get, events=events, mqtt=bridges),
                host="0.0.0.0",
                port=int(os.environ.get("HUB_PORT", "8767")), log_level="warning", log_config=logs.uvicorn_config(),
                timeout_graceful_shutdown=3)  # open live-update streams never end by themselves


def register_settings(modules) -> None:
    """The modules' settings join the hub's: shared (an admin's), validated by their range."""
    from .store import HUB_DEFAULTS, INT_RANGES
    for m in modules:
        for s in m.settings:
            HUB_DEFAULTS.setdefault(s.key, s.default)
            SYSTEM_SETTINGS.add(s.key)
            INT_RANGES[s.key] = (s.minimum, s.maximum)


def start_modules(modules, data: Path, db: HubDB, repositories, publisher: Publisher) -> HubContext:
    """Start each module in the hub (its store, its background work). Returns the context they were given."""
    hub = HubContext(data=data, db=db, repositories=repositories, wake=publisher.wake.set)
    register_settings(modules)
    for m in modules:
        m.hub_start(hub)
        log.info("module %s started", m.id)
    return hub


class People:
    """Each person's services (notes, PR reviews, Focus, Ask, the Day page), made the first time they're needed.

    The owner's new notes stay in <data>/notes, where they were before there were users; everyone else's go in
    <data>/users/<id>/notes. OWNER_NAMES (the names meetings use for the owner) is the owner's alone; everyone sets
    theirs in Settings (my_names).
    """

    def __init__(self, db: HubDB, repositories: RepositoryList, data: Path, cfg, admin_token: str,
                 events: Events | None = None, llm_token: str = ""):
        self.db, self.repositories, self.data, self.cfg, self.admin_token = db, repositories, data, cfg, admin_token
        self.llm_token = llm_token  # for the enricher's /llm/* routes (its only access there)
        self.events = events or Events()
        self.search_url = os.environ.get("SEARCH_URL", "http://notesearch-mcp:8765")
        self.enricher_url = os.environ.get("ENRICHER_URL", "http://notesearch-enricher:8766")
        self.publisher = None
        self._made: dict[int, SimpleNamespace] = {}
        self._lock = threading.Lock()

    def _notes_changed(self):
        if self.publisher:
            self.publisher.notes_changed()

    def get(self, user: int) -> SimpleNamespace:
        with self._lock:
            if user not in self._made:
                self._made[user] = self._make(user)
            return self._made[user]

    def focus_pairs(self):
        return [(p.priorities, p.settings) for p in (self.get(u["id"]) for u in self.db.users())]

    def _make(self, user: int) -> SimpleNamespace:
        from .day import Day
        from .reports import Reports
        db, cfg, tz = self.db, self.cfg, self.cfg.tz
        today = lambda: datetime.now(tz).date()
        settings = lambda: db.settings(user)
        folder = self.data / "notes" if user == OWNER else self.data / "users" / str(user) / "notes"
        notes = NoteStore(folder, tz, on_change=self._notes_changed)
        names = cfg.owner_names if user == OWNER else []
        # calls carry the person (X-User-Id): to the search server with ADMIN_TOKEN, to the enricher's model calls
        # with LLM_TOKEN. Every feature asks one Models (hub/models.py) for its model calls.
        from .models import EnricherModels
        models = EnricherModels(self.enricher_url, self.llm_token, user, settings)
        reviews = Reviews(db, self.repositories, settings, lambda: db.connectors_with_secrets(user), search_url=self.search_url,
                          search_token=self.admin_token, enricher_url=self.enricher_url, admin_token=self.llm_token,
                          user=user, models=models)
        threading.Thread(target=reviews.watch_loop, name=f"review-watcher-{user}", daemon=True).start()
        priorities = Priorities(db, settings, self.search_url, self.admin_token, self.enricher_url, self.llm_token,
                                names, reviews, today=today, user=user, models=models)
        priorities.reports = Reports(db, settings, self.enricher_url, self.llm_token, today=today, user=user,
                                     models=models)
        priorities.tz = tz
        ask = Ask(db, settings, self.search_url, self.admin_token, self.enricher_url, self.llm_token, priorities,
                  today=today, owner_names=names, user=user, models=models)
        ask.reviews = reviews  # questions about a PR review
        documents = Documents(db, user=user)
        documents.on_change = lambda: self.events.publish(user, "documents")
        ask.documents = documents  # Ask writes and revises the person's documents
        from .mcp_client import McpConnections
        from .sandbox import EnricherSandbox
        ask.sandbox = EnricherSandbox(self.enricher_url, self.llm_token, user)  # run_code (offload/runner)
        ask.mcp = McpConnections(db, settings, user=user)  # the person's MCP servers
        from .memory import Memories
        memories = Memories(db, settings, user=user)
        memories.on_change = lambda: self.events.publish(user, "memories")
        ask.memory = memories  # what the person asked to be remembered
        day = Day(db, notes, priorities, tz, self.search_url, self.admin_token, user=user)
        from .digest import Digests
        digests = Digests(db, settings, self.enricher_url, self.llm_token, tz, names, user=user, models=models)
        digests.on_change = lambda topic: self.events.publish(user, topic)
        # background changes (a review finishing, new PR comments, new Focus items) reach this person's open pages
        reviews.on_change = priorities.on_change = lambda topic: self.events.publish(user, topic)
        from .metrics import Metrics
        return SimpleNamespace(user=user, notes=notes, reviews=reviews, priorities=priorities, ask=ask, day=day,
                               settings=settings, metrics=Metrics(db, day, tz, user=user), documents=documents,
                               digests=digests, models=models, memories=memories)
