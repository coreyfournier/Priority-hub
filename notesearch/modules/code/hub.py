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
from .. import HubContext

log = logging.getLogger("notesearch.hub")

QUIET_SECONDS = 300  # a sync in progress: publish when it ends, or after this long regardless
KEEP_SNAPSHOTS = 2


def open_store(repositories):
    """The implementations in use: files in SQLite (code.db, beside the repository list), searched through a Tantivy
    index in the folder beside it."""
    from .repos.index import TantivyCodeIndex
    from .repos.store import SqliteCodeStore
    return SqliteCodeStore(repositories, TantivyCodeIndex(Path(repositories.path).parent / "code-index"))


class CodeHub:
    def __init__(self, hub: HubContext, store=None):
        self.hub = hub
        self.store = store or open_store(hub.repositories)
        self.published = None
        self.changed_at = 0.0

    # ------------------------------------------------------------ routes (collectors)

    def routes(self) -> list:
        hub, store = self.hub, self.store

        async def begin(request):
            try:
                body = await hub.body_json(request)
                sync = store.begin(body.get("connector") or "", body.get("key") or "", str(body.get("commit") or ""),
                                   hub.user_of(request))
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
            store.code_problem(str(body.get("key") or ""), str(body.get("message") or ""), hub.user_of(request))
            return JSONResponse({"ok": True})

        return [Route("/ingest/v1/code/begin", begin, methods=["POST"]),
                Route("/ingest/v1/code/files", files, methods=["POST"]),
                Route("/ingest/v1/code/end", end, methods=["POST"]),
                Route("/ingest/v1/code/problem", problem, methods=["POST"])]

    # ------------------------------------------------------------ the code snapshot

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
