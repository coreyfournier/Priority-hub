"""The code module in the hub: its store, the collectors' code sync (begin, files, end), and the code snapshot that the
search server opens.

Collectors fetch a repository's branch as an archive when its head commit changed and upload its text files in a
begin, files, end sync. Unchanged files are not reindexed; files missing from the sync are deleted.
"""
import logging
import time
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from ...hub import snapshots
from ...hub.repositories import connector_org, org_for_legacy_user
from .. import HubContext

log = logging.getLogger("notesearch.hub")

QUIET_SECONDS = 300  # a sync in progress: publish when it ends, or after this long regardless
KEEP_SNAPSHOTS = 2


def open_store(path: Path, repositories, org_of_legacy_user=None):
    """The implementations in use: files in SQLite (code.db), searched through a Tantivy index in the folder beside
    it."""
    from .repos.index import TantivyCodeIndex
    from .repos.store import SqliteCodeStore
    return SqliteCodeStore(path, repositories, TantivyCodeIndex(path.parent / "code-index"), org_of_legacy_user)


class CodeHub:
    def __init__(self, hub: HubContext, store=None):
        self.hub = hub
        self.store = store or open_store(hub.data / "code.db", hub.repositories,
                                         lambda user: org_for_legacy_user(hub.db, user))
        self.published = None
        self.changed_at = 0.0

    # ------------------------------------------------------------ routes (collectors)

    def routes(self) -> list:
        hub, store = self.hub, self.store

        async def begin(request):
            try:
                body = await hub.body_json(request)
                user, connector = hub.user_of(request), body.get("connector") or ""
                org = connector_org(hub.db, connector, user)
                if org is None:
                    return hub.err("this connector has no organization: choose the one its code belongs to in Settings, Connectors", 403)
                sync = store.begin(org, connector, body.get("key") or "", str(body.get("commit") or ""), user)
            except ValueError as e:
                return hub.err(str(e))
            self.changed_at = time.time()
            return JSONResponse({"sync": sync})

        async def files(request):
            try:
                body = await hub.body_json(request)
                got = body.get("files")
                if not isinstance(got, list) or len(got) > 2000:
                    return hub.err("files must be a list of at most 2000")
                n = await run_in_threadpool(store.add_files, str(body.get("sync") or ""), got, hub.user_of(request))
            except ValueError as e:
                return hub.err(str(e))
            self.changed_at = time.time()
            return JSONResponse({"stored": n})

        async def end(request):
            try:
                body = await hub.body_json(request)
                r = await run_in_threadpool(store.end, str(body.get("sync") or ""), str(body.get("message") or ""),
                                            hub.user_of(request))
            except ValueError as e:
                return hub.err(str(e))
            hub.wake()
            return JSONResponse(r)

        async def problem(request):
            try:
                body = await hub.body_json(request)
            except ValueError as e:
                return hub.err(str(e))
            user, key = hub.user_of(request), str(body.get("key") or "")
            if body.get("connector"):
                org = connector_org(hub.db, str(body["connector"]), user)
            else:  # a collector from before organizations: the repository's organization among the person's
                org = (hub.repositories.find(key, user) or {}).get("org")
            if org is not None:
                store.code_problem(org, key, str(body.get("message") or ""))
            return JSONResponse({"ok": True})

        return [Route("/ingest/v1/code/begin", begin, methods=["POST"]),
                Route("/ingest/v1/code/files", files, methods=["POST"]),
                Route("/ingest/v1/code/end", end, methods=["POST"]),
                Route("/ingest/v1/code/problem", problem, methods=["POST"])]

    # ------------------------------------------------------------ the code snapshot

    def code_repos(self, connector: dict, user: int) -> list[dict]:
        org = connector_org(self.hub.db, connector["name"], user)
        return self.store.code_repos(org, connector["name"], user) if org is not None else []

    def publish(self, out: Path) -> None:
        """Publish code.db and the index when either (or the repository list) changed and has been quiet for a moment
        (a sync sends many batches)."""
        key = (self.store.version, self.hub.repositories.version)
        folder = out / "code"
        if key == self.published and (folder / "CURRENT").exists():
            return
        if self.store.syncs and time.time() - self.changed_at < QUIET_SECONDS:
            return
        try:
            snap_id = snapshots.publish(folder, self.store.publish, keep=KEEP_SNAPSHOTS)  # code.db and the index
            self.published = key
            log.info("published code snapshot %s", snap_id)
        except Exception:
            log.exception("publishing the code snapshot failed")
