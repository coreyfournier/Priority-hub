"""The enrichment worker: finds pending inputs, runs enabled enrichers and publishes enrichment snapshots."""
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from ..searchindex import SnapshotReader, _prune
from .db import MAX_ATTEMPTS, EnrichDB, fingerprint
from .enrichers import Enricher, Input
from .ollama import FALLBACK, Ollama, as_user
from .. import users

log = logging.getLogger("notesearch.enricher")

TIME_SLICE = 60          # seconds one enricher may run before the next one in its lane gets a turn
PUBLISH_CHECK = 10       # how often the publisher looks for new results or a changed enabled set
PUBLISH_EVERY = 60       # minimum seconds between snapshots while results keep arriving
IDLE_SLEEP = 15

# Enrichers in one lane share a thread and take turns; lanes run in parallel so slow AI work never holds up the fast
# CPU-only enrichers (and the other way round).
LANES = {
    "cpu": ["entities", "ocr", "embeddings"],
    "links": ["links"],
    "ai": ["sensitivity", "summaries", "image_descriptions", "next_steps"],
}


def owners(db) -> dict[str, int]:
    """Whose each enrichment input is: sections and documents by id, images by their md5 (the first document that
    has the image, when several people have the same one)."""
    out: dict[str, int] = {}
    for doc_id, user, attachments in db.execute("SELECT doc_id, user_id, attachments FROM documents"):
        out[doc_id] = user
        if attachments and attachments != "{}":
            try:
                for att in json.loads(attachments).values():
                    if att.get("md5"):
                        out.setdefault(att["md5"], user)
            except (ValueError, AttributeError):
                pass  # an unreadable attachments list: its images stay everyone's
    for section_id, user in db.execute("SELECT section_id, user_id FROM sections"):
        out[section_id] = user
    return out


class _Wake:
    """Wakes every lane (and the publisher) at once, e.g. after a settings change."""

    def __init__(self):
        self.events: list[threading.Event] = []

    def new(self) -> threading.Event:
        e = threading.Event()
        self.events.append(e)
        return e

    def set(self) -> None:
        for e in self.events:
            e.set()


class Worker:
    def __init__(self, edb: EnrichDB, enrichers: dict[str, Enricher], reader: SnapshotReader, ollama: Ollama,
                 published: Path, out_dir: Path):
        self.edb = edb
        self.enrichers = enrichers
        self.reader = reader
        self.ollama = ollama
        self.blobs = published / "blobs"
        self.out_dir = out_dir
        self.wake = _Wake()
        self.status = {name: {"pending": None, "current": None, "last_error": None, "waiting": None}
                       for name in enrichers}
        self._inputs: dict[str, list[Input]] = {}
        self._owners: dict[str, int] = {}  # input key -> whose document it is, so its AI cost is theirs
        self._inputs_key = None
        self._inputs_lock = threading.Lock()
        self._dirty = True  # publish once at start so the indexer sees the enabled set
        self._published_enabled = None
        self.last_publish = None
        self.snapshot_id = None

    # ------------------------------------------------------------ inputs

    def _refresh_inputs(self) -> bool:
        snap = self.reader.current()
        if snap is None:
            return False
        with self._inputs_lock:
            key = (snap.id, self.edb.config_version)
            if key == self._inputs_key:
                return True
            with snap.db() as db:
                try:
                    self._owners = owners(db)
                except Exception:
                    log.exception("listing whose documents are whose failed: AI costs go to everyone (user 0)")
                    self._owners = {}
                for name, enricher in self.enrichers.items():
                    try:
                        self._inputs[name] = enricher.inputs(db, self.edb.settings(name), self.blobs)
                    except Exception:
                        log.exception("listing inputs for %s failed", name)
                        self._inputs[name] = []
                    if self.edb.prune(name, {i.key for i in self._inputs[name]}):
                        self._dirty = True
            self._inputs_key = key
            self.snapshot_id = snap.id
        return True

    def pending(self, name: str, settings: dict) -> list[tuple[Input, str]]:
        enricher = self.enrichers[name]
        states = self.edb.states(name)
        now = time.time()
        stale = enricher.stale_after(settings)
        out = []
        with self._inputs_lock:
            inputs = list(self._inputs.get(name, []))
        for item in inputs:
            fp = fingerprint(name, enricher.version, settings, item.fp)
            st = states.get(item.key)
            if (st is None or st["fingerprint"] != fp
                    or (st["status"] == "failed" and st["attempts"] < MAX_ATTEMPTS and st["next_try"] <= now)
                    or (stale and st["status"] != "failed" and now - st["updated"] > stale)):
                out.append((item, fp))
        return out

    # ------------------------------------------------------------ threads

    def start(self) -> None:
        for lane, names in LANES.items():
            names = [n for n in names if n in self.enrichers]
            threading.Thread(target=self._lane, args=(names, self.wake.new()), name=f"enrich-{lane}",
                             daemon=True).start()
        threading.Thread(target=self._publisher, args=(self.wake.new(),), name="enrich-publisher", daemon=True).start()

    def _lane(self, names: list[str], wake: threading.Event) -> None:
        while True:
            worked = False
            try:
                if self._refresh_inputs():
                    for name in names:
                        worked |= self._run_enricher(name)
            except Exception:
                log.exception("enrichment lane %s failed", names)
            if not worked:
                wake.wait(IDLE_SLEEP)
                wake.clear()

    def _publisher(self, wake: threading.Event) -> None:
        while True:
            try:
                enabled = tuple(self.edb.enabled())
                due = self.last_publish is None or time.monotonic() - self.last_publish >= PUBLISH_EVERY
                if enabled != self._published_enabled or (self._dirty and due):
                    self._publish()
            except Exception:
                log.exception("publishing the enrichment snapshot failed")
            wake.wait(PUBLISH_CHECK)
            wake.clear()

    def _run_enricher(self, name: str) -> bool:
        # background AI work falls back where the wake settings say when the GPU PC is not there
        fallback = self.edb.wake_settings()["fallback"] if hasattr(self.edb, "wake_settings") else None
        token = FALLBACK.set(fallback)
        try:
            return self._run_enricher_now(name)
        finally:
            FALLBACK.reset(token)

    def _run_enricher_now(self, name: str) -> bool:
        enricher = self.enrichers[name]
        settings = self.edb.settings(name)
        if not settings["enabled"]:
            self.status[name].update(pending=None, current=None, waiting=None)
            return False
        todo = self.pending(name, settings)
        self.status[name]["pending"] = len(todo)
        if not todo:
            self.status[name]["waiting"] = None
            return False
        model = enricher.model(settings)
        waker = getattr(self.ollama, "waker", None)
        if model and name in LANES["ai"] and waker is not None and self.ollama.has_agent() \
                and not self.ollama.queue.paused and waker.hold():
            # the GPU PC is being woken: leave the work for it (the lane looks again in IDLE_SLEEP seconds)
            self.status[name]["waiting"] = "waiting for the GPU PC to wake"
            return False
        self.status[name]["waiting"] = None
        if model:
            if not self.ollama.available():
                self.status[name]["last_error"] = "Ollama is not reachable"
                return False
            try:
                self.ollama.ensure_model(model)
            except Exception as e:
                self.status[name]["last_error"] = f"model {model}: {e}"
                log.warning("could not get model %s: %s", model, e)
                return False
        return self._run_slice(name, enricher, todo)

    def _run_slice(self, name: str, enricher: Enricher, todo) -> bool:
        started = time.monotonic()
        done = 0
        while todo and time.monotonic() - started < TIME_SLICE:
            settings = self.edb.settings(name)
            if not settings["enabled"]:
                break  # turned off: stop right away
            # a batch is one person's documents, so the AI cost of it is theirs (0: not one person's, e.g. a link)
            owner = self._owners.get(todo[0][0].key, users.SYSTEM)
            n = 1
            while n < min(enricher.batch, len(todo)) and self._owners.get(todo[n][0].key, users.SYSTEM) == owner:
                n += 1
            batch, todo = todo[:n], todo[n:]
            self.status[name]["current"] = batch[0][0].key
            pool = getattr(self, "ollama", None)  # the AI pool, which notes the model that answers
            if hasattr(pool, "reset_used"):
                pool.reset_used()
            try:
                results = as_user(owner, enricher.process_batch, [item for item, _ in batch], settings)
            except Exception as e:
                log.exception("%s failed on a batch", name)
                self.status[name]["last_error"] = f"{type(e).__name__}: {e}"[:300]
                results = None
            used = pool.used() if hasattr(pool, "used") else None  # the model that answered, if any
            model_id = self.edb.model_id(used[0]) if used else None
            endpoint_id = self.edb.endpoint_id(used[1], used[2]) if used else None
            for i, (item, fp) in enumerate(batch):
                r = results[i] if results else None
                if r is None:
                    self.edb.save(name, item.key, fp, "failed", "batch_error")
                    continue
                self.edb.save(name, item.key, fp, r.status, r.reason, r.text, r.data, r.vector, model_id, endpoint_id)
                if r.status == "failed":
                    self.status[name]["last_error"] = f"{item.key}: {r.reason}"
            done += len(batch)
            self._dirty = True
        self.status[name].update(current=None, pending=len(todo))
        if done:
            log.info("%s: processed %d item(s), %d still pending", name, done, len(todo))
        return done > 0

    # ------------------------------------------------------------ publishing

    def _publish(self) -> None:
        enabled = self.edb.enabled()
        snaps = self.out_dir / "snapshots"
        snaps.mkdir(parents=True, exist_ok=True)
        snap_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        tmp = snaps / f".tmp-{snap_id}"
        tmp.mkdir()
        out = sqlite3.connect(tmp / "annotations.db")
        out.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE annotations (enricher TEXT, key TEXT, text TEXT, data TEXT, model_id INTEGER,
                                      endpoint_id INTEGER, PRIMARY KEY (enricher, key));
            CREATE TABLE models (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE endpoints (id INTEGER PRIMARY KEY, name TEXT, local INTEGER);
            CREATE TABLE vectors (key TEXT PRIMARY KEY, model TEXT, vector BLOB);
        """)
        import json
        out.execute("INSERT INTO meta VALUES ('enabled', ?)", (json.dumps(enabled),))
        with self.edb.lock:
            out.executemany("INSERT INTO models VALUES (?, ?)", [(m["id"], m["name"]) for m in self.edb.models()])
            out.executemany("INSERT INTO endpoints VALUES (?, ?, ?)",
                            [(e["id"], e["name"], e["local"]) for e in self.edb.endpoints()])
            for name in enabled:
                rows = self.edb.conn.execute("SELECT key, text, data, vector, model_id, endpoint_id FROM results WHERE enricher = ? AND "
                                             "status = 'done'", (name,)).fetchall()
                if name == "embeddings":
                    model = self.edb.settings(name)["model"]
                    out.executemany("INSERT INTO vectors VALUES (?, ?, ?)",
                                    [(r["key"], model, r["vector"]) for r in rows if r["vector"]])
                else:
                    out.executemany("INSERT INTO annotations VALUES (?, ?, ?, ?, ?, ?)",
                                    [(name, r["key"], r["text"], r["data"], r["model_id"], r["endpoint_id"])
                                     for r in rows if r["text"]])
        out.commit()
        out.close()
        for root, dirs, files in os.walk(tmp):
            os.chmod(root, 0o755)
            for f in files:
                os.chmod(os.path.join(root, f), 0o644)
        os.rename(tmp, snaps / snap_id)
        pointer = self.out_dir / "CURRENT.tmp"
        pointer.write_text(snap_id)
        os.chmod(pointer, 0o644)
        os.replace(pointer, self.out_dir / "CURRENT")
        _prune(snaps, snap_id)
        self._dirty = False
        self._published_enabled = tuple(enabled)
        self.last_publish = time.monotonic()
        log.info("published enrichment snapshot %s (enabled: %s)", snap_id, ", ".join(enabled) or "none")
