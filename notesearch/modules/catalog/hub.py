"""The catalog module in the hub: uploads from the collector (notesearch/collect/catalog.py) and the catalog snapshot.

An upload is begin (the manifest: which projects and deltas the uploader has), then each project the hub asked for,
then each delta it asked for, then end. The hub asks for a project when its commit or the SHA-256 of its enriched
document differs from what it holds (enrichment can change a project whose repository didn't move), and for a delta
when it holds changes, its toCommit is the manifest's commit for the project, and it isn't stored yet. At the end,
projects no longer in the manifest go (their changes stay) and the shared view of topics and queues is rebuilt.
Nothing changes when nothing was sent: running an upload twice writes nothing the second time.

A catalog belongs to an organization: the one the uploader names, which they must manage, else the first they manage.
"""
import logging
import time
import uuid
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from ... import access
from ...hub import snapshots
from .. import HubContext
from . import ingest

log = logging.getLogger("notesearch.hub")
KEEP_SNAPSHOTS = 2
SYNC_HOURS = 6  # an upload not ended in this long is forgotten


def open_store(path: Path):
    """The implementation in use: SQLite."""
    from .repos.store import SqliteCatalogStore
    return SqliteCatalogStore(path)


class CatalogHub:
    def __init__(self, hub: HubContext, store=None):
        self.hub = hub
        self.store = store or open_store(hub.data / "catalog.db")
        self.syncs: dict[str, dict] = {}
        self.published = None

    # ------------------------------------------------------------ an upload

    def begin(self, user: int, body: dict) -> dict:
        scope = access.hub_scope(self.hub.db, user)
        org = body.get("org")  # always named: a default could put one organization's catalog in another
        if org is None:
            raise ValueError("name the organization this catalog belongs to (the uploader's --org)")
        if not isinstance(org, int) or isinstance(org, bool) or not scope.manages(org):
            raise PermissionError("only an admin of an organization can upload its catalog")
        if str(body.get("schemaVersion")) not in ingest.SCHEMA_VERSIONS:
            raise ValueError(f"catalog schemaVersion {body.get('schemaVersion')!r} is not one this hub reads "
                             f"({', '.join(ingest.SCHEMA_VERSIONS)})")
        projects = [p for p in body.get("projects") or [] if isinstance(p, dict) and p.get("name")]
        held = self.store.project_state(org)
        want, skipped = [], []
        for p in projects:
            if str(p.get("schemaVersion") or body.get("schemaVersion")) not in ingest.SCHEMA_VERSIONS:
                skipped.append(p["name"])  # kept as it was; a bump means a breaking change
                log.warning("catalog: %s has schemaVersion %s: skipped", p["name"], p.get("schemaVersion"))
                continue
            have = held.get(p["name"])
            if not have or have["commit"] != (p.get("commit") or "") or have["sha256"] != p.get("sha256"):
                want.append(p["name"])
        by_name = {p["name"]: p for p in projects}
        deltas = []
        for d in body.get("deltas") or []:
            m = by_name.get(d.get("project"))
            if not m or not d.get("hasChanges") or d.get("toCommit") != m.get("commit"):
                continue
            key = f"{d['project']}:{d['toCommit']}" if d.get("toCommit") else f"{d['project']}:{d.get('crawledAt')}"
            if not self.store.has_change(org, key):
                deltas.append(d["project"])
        now = time.time()
        self.syncs = {k: s for k, s in self.syncs.items() if now - s["started"] < SYNC_HOURS * 3600}
        sync = uuid.uuid4().hex
        self.syncs[sync] = {"user": user, "org": org, "started": now, "manifest": by_name, "want": set(want),
                            "deltas": set(deltas), "skipped": skipped, "sent": 0, "changes": 0}
        return {"sync": sync, "org": org, "projects": want, "deltas": deltas, "skipped": skipped}

    def _sync(self, sync: str, user: int) -> dict:
        s = self.syncs.get(sync)
        if not s or s["user"] != user:
            raise ValueError("unknown or expired upload; start again")
        return s

    def project(self, user: int, body: dict) -> dict:
        s = self._sync(str(body.get("sync") or ""), user)
        m = body.get("manifest") or {}
        name = m.get("name")
        if name not in s["want"]:
            raise ValueError(f"{name!r} wasn't asked for in this upload")
        doc = body.get("document")
        if not isinstance(doc, dict):
            raise ValueError("document must be the enriched project document")
        if "base" in doc and "head" in doc:
            raise ValueError("that is a PR crawl, which isn't ingested")
        built = ingest.build({**s["manifest"][name], **m}, doc)
        self.store.replace_project(s["org"], built["project"], str(m.get("sha256") or s["manifest"][name].get("sha256")),
                                   built["nodes"], built["edges"], built["areas"])
        s["want"].discard(name)
        s["sent"] += 1
        return {"project": name, "nodes": len(built["nodes"]), "edges": len(built["edges"])}

    def delta(self, user: int, body: dict) -> dict:
        s = self._sync(str(body.get("sync") or ""), user)
        d = body.get("delta") or {}
        name = d.get("project")
        if name not in s["deltas"]:
            raise ValueError(f"no delta for {name!r} was asked for in this upload")
        row = ingest.change(s["manifest"][name], d, str(body.get("markdown") or ""))
        if row:
            self.store.add_change(s["org"], row)
            s["changes"] += 1
        s["deltas"].discard(name)
        return {"project": name, "stored": bool(row)}

    def end(self, user: int, body: dict) -> dict:
        sync = str(body.get("sync") or "")
        s = self._sync(sync, user)
        del self.syncs[sync]
        held = self.store.project_state(s["org"])
        gone = sorted(set(held) - set(s["manifest"]))
        removed = self.store.remove_projects(s["org"], gone)
        if s["sent"] or removed:
            declared, edges, events = self.store.transport_inputs(s["org"])
            self.store.replace_transports(s["org"], ingest.transports(declared, edges, events))
        if s["sent"] or removed or s["changes"]:
            self.hub.wake()
        return {"ok": True, "projects": s["sent"], "changes": s["changes"], "removed": removed,
                "skipped": s["skipped"], "missing": sorted(s["want"])}

    # ------------------------------------------------------------ routes (the collector)

    def routes(self) -> list:
        hub = self.hub

        def handler(fn):
            async def run(request):
                try:
                    body = await hub.body_json(request)
                    return JSONResponse(await run_in_threadpool(fn, hub.user_of(request), body))
                except PermissionError as e:
                    return hub.err(str(e), 403)
                except ValueError as e:
                    return hub.err(str(e))
            return run

        return [Route("/ingest/v1/catalog/begin", handler(self.begin), methods=["POST"]),
                Route("/ingest/v1/catalog/project", handler(self.project), methods=["POST"]),
                Route("/ingest/v1/catalog/delta", handler(self.delta), methods=["POST"]),
                Route("/ingest/v1/catalog/end", handler(self.end), methods=["POST"])]

    # ------------------------------------------------------------ the catalog snapshot

    def publish(self, out: Path) -> None:
        if self.syncs and any(s["sent"] for s in self.syncs.values()):
            return  # an upload is under way: publish when it ends
        key = (self.store.version, self.hub.db.settings_version)
        if self.published == key and (out / "catalog" / "CURRENT").exists():
            return
        from . import MODULE
        values = self.hub.db.settings()
        settings = {s.key: values.get(s.key, s.default) for s in MODULE.settings}  # the limits, for the search server
        try:
            snap = snapshots.publish(out / "catalog", lambda dest: self.store.publish(dest, settings),
                                     keep=KEEP_SNAPSHOTS)
            self.published = key
            log.info("published catalog snapshot %s", snap)
        except Exception:
            log.exception("publishing the catalog snapshot failed")
