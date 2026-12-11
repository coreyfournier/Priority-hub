"""Indexer service: keeps notes.db and the search index in step with Note Station's files and publishes snapshots.

Run: python -m notesearch.indexer
"""
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path

from . import config, linker, sensitivity, sources, store, textproc
from .notestation import DEFAULT_NOTEBOOK_NAME, ROOT_SUFFIX, Item, NoteStationFiles
from .searchindex import INDEX_VERSION, IndexBuilder, publish
from .users import OWNER

log = logging.getLogger("notesearch.indexer")


class Indexer:
    def __init__(self, cfg: config.Config):
        self.cfg = cfg
        self.files = NoteStationFiles(cfg.notes_dir)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = cfg.data_dir / "notes.db"
        self.index_dir = cfg.data_dir / "index"
        self._reset_if_outdated()
        self.conn = store.connect(self.db_path)
        store.set_meta(self.conn, "schema_version", store.SCHEMA_VERSION)
        store.set_meta(self.conn, "index_version", INDEX_VERSION)
        self.conn.commit()
        self.index = IndexBuilder(self.index_dir)
        self.blobs = cfg.published_dir / "blobs"
        self._enrichment = None  # (snapshot id, annotations by kind, vectors)
        self._model_of: dict[tuple[str, str], tuple] = {}  # (enricher, key) -> (model id, endpoint id)
        self._ai_models: list[tuple] = []  # (id, name), from the same snapshot
        self._ai_endpoints: list[tuple] = []  # (id, name, local)
        self._enrich_enabled: set[str] = set()  # the enrichers turned on in that snapshot
        self.hub_dir = Path(os.environ.get("HUB_DIR", "/hub"))

    def _reset_if_outdated(self) -> None:
        """Start from scratch when the stored data was written by an incompatible version."""
        if not self.db_path.exists():
            shutil.rmtree(self.index_dir, ignore_errors=True)
            return
        conn = store.connect(self.db_path)
        versions = (store.get_meta(conn, "schema_version"), store.get_meta(conn, "index_version"))
        conn.close()
        if versions != (store.SCHEMA_VERSION, INDEX_VERSION):
            log.info("stored data is from version %s, rebuilding from scratch", versions)
            for suffix in ("", "-wal", "-shm"):
                Path(f"{self.db_path}{suffix}").unlink(missing_ok=True)
            shutil.rmtree(self.index_dir, ignore_errors=True)

    def _names(self, user: int) -> frozenset[str]:
        """The names that mean the user themself (left out of people): OWNER_NAMES, for the owner only."""
        return self.cfg.owner_names if user == OWNER else frozenset()

    # ------------------------------------------------------------ sync

    def sync(self) -> bool:
        """Bring everything up to date. Returns True when a new snapshot was published."""
        started = time.monotonic()
        ids = self.files.list_ids()
        current = {i: self.files.signature(i) for i in ids}
        known = store.item_signatures(self.conn)
        changed = {i for i, sig in current.items() if known.get(i) != sig}
        removed = set(known) - set(current)
        first_publish = not (self.cfg.published_dir / "CURRENT").exists()
        # hub documents (ingested items, new notes) are tracked in the same items table with category "hub"
        hub_known = {i for i, c in self.conn.execute("SELECT item_id, category FROM items") if c == "hub"}
        changed -= hub_known
        removed -= hub_known
        hub_id = sources.snapshot_id(self.hub_dir)
        hub_changed = hub_id != store.get_meta(self.conn, "hub_snapshot", "")
        enrich_id = self._enrichment_snapshot_id()
        enrichment_changed = enrich_id != store.get_meta(self.conn, "enrich_snapshot")
        if not changed and not removed and not first_publish and not enrichment_changed and not hub_changed:
            return False

        items = {i: self.files.load(i) for i in changed}
        items = {i: it for i, it in items.items() if it is not None}

        # notebooks first: a renamed notebook means its notes need updating
        renamed = set()
        for it in items.values():
            if it.category == "notebook":
                name = it.title or (DEFAULT_NOTEBOOK_NAME if it.preset else "(untitled notebook)")
                user = self.cfg.note_station_user(it.id)
                if user is None:
                    store.set_item(self.conn, it.id, "notebook", current[it.id], "no_user")
                    continue
                old = self.conn.execute("SELECT name FROM notebooks WHERE notebook_id = ?", (it.id,)).fetchone()
                if not old or old[0] != name:
                    renamed.add(it.id)
                self.conn.execute("INSERT INTO notebooks VALUES (?, ?, ?) ON CONFLICT (notebook_id) DO UPDATE SET "
                                  "name = excluded.name, user_id = excluded.user_id", (it.id, user, name))
                store.set_item(self.conn, it.id, "notebook", current[it.id], "notebook")
        if renamed:
            q = f"SELECT doc_id FROM documents WHERE notebook_id IN ({','.join('?' * len(renamed))})"
            for (doc_id,) in self.conn.execute(q, list(renamed)).fetchall():
                if doc_id not in items and (it := self.files.load(doc_id)):
                    items[doc_id] = it
        notebooks = dict(self.conn.execute("SELECT notebook_id, name FROM notebooks").fetchall())

        touched = set()
        for it in items.values():
            if it.category == "notebook":
                continue
            touched |= store.attached_ids(self.conn, it.id)  # attached transcripts are re-created with the note
            if self.cfg.note_station_user(it.id) is None:  # an account no user was given (NOTE_STATION_USERS)
                store.delete_document(self.conn, it.id)
                store.set_item(self.conn, it.id, it.category, current.get(it.id), "no_user")
            elif it.recycled:
                store.delete_document(self.conn, it.id)
                store.set_item(self.conn, it.id, it.category, current.get(it.id), "trashed")
            else:
                self._put(it, notebooks)
                store.set_item(self.conn, it.id, it.category, current.get(it.id), "indexed")
            touched.add(it.id)
            touched |= store.attached_ids(self.conn, it.id)
        for item_id in removed:
            touched |= store.attached_ids(self.conn, item_id)
            store.delete_item(self.conn, item_id)
        if hub_changed:
            hub_touched, hub_removed = self._sync_hub(hub_id)
            touched |= hub_touched
            removed |= hub_removed
            store.set_meta(self.conn, "hub_snapshot", hub_id)

        # enrichment first: names read from screenshots (OCR) count as mentions in the people pass
        touched |= self._merge_enrichment(enrich_id, None if enrichment_changed else touched - removed)
        touched |= self._update_people(touched)
        try:
            changed_links = linker.link_all(self.conn, sources.load_overrides(self.hub_dir, hub_id), self.cfg.owner_names)
            if changed_links:
                log.info("transcript links changed for %d documents", len(changed_links))
        except Exception:
            log.exception("linking transcripts to notes failed; keeping the previous links")
        try:
            self._update_sensitive(touched - removed, enrich_id, hub_id)
        except Exception:
            log.exception("updating sensitive documents failed; keeping the previous ones")
        store.set_meta(self.conn, "enrich_snapshot", enrich_id)
        self.conn.commit()

        self.index.update(self.conn, touched - removed, removed)
        self.index.collect_garbage()
        self._copy_blobs(touched - removed)
        snap = publish(self.index_dir, self.conn, self.cfg.published_dir)
        log.info("synced %d changed and %d removed items in %.1fs, published snapshot %s",
                 len(changed), len(removed), time.monotonic() - started, snap)
        return True

    def _sync_hub(self, hub_id: str) -> tuple[set[str], set[str]]:
        """Apply the hub snapshot: add or replace changed documents, delete ones no longer published."""
        try:
            docs = sources.load(self.hub_dir, hub_id)
        except Exception:
            log.exception("could not read hub snapshot %s; keeping the hub documents already indexed", hub_id)
            return set(), set()
        known = {r[0]: r[1] for r in self.conn.execute("SELECT item_id, signature FROM items WHERE category = 'hub'")}
        touched, removed = set(), set(known) - set(docs)
        for doc_id in removed:
            store.delete_item(self.conn, doc_id)
        for doc_id, row in docs.items():
            # an HTML item's text depends on the converter too: a new conversion indexes it again
            sig = row["signature"] + (f"|html{textproc.HTML_TEXT_VERSION}" if row["format"] == "html" else "")
            if "thread" in row.keys() and row["thread"]:
                sig += "|thread"  # chats published before threads existed are read again once, to get theirs
            if known.get(doc_id) == sig:
                continue
            user = row["user_id"] if "user_id" in row.keys() else OWNER
            doc, rows = sources.document(row, self.cfg.tz, self._names(user))
            store.put_document(self.conn, doc, rows)
            store.set_item(self.conn, doc_id, "hub", sig, "indexed")
            touched.add(doc_id)
        if touched or removed:
            log.info("hub snapshot %s: %d documents added or changed, %d removed", hub_id, len(touched), len(removed))
        return touched, removed

    def _put(self, it: Item, notebooks: dict[str, str]) -> None:
        user = self.cfg.note_station_user(it.id)
        owner_names = self._names(user)
        notebook_id = it.parent_id if it.parent_id and not it.parent_id.endswith(ROOT_SUFFIX) else None
        notebook = notebooks.get(notebook_id, "") if notebook_id else ""
        mdate = textproc.meeting_date(it.title, it.ctime, self.cfg.tz).isoformat()
        if it.category == "todo":
            text = "\n".join(t for t in (it.title, it.todo.get("comment", "")) if t)
            sections = [textproc.Section(section_id=f"{it.id}/todo~1", seq=0, heading="", text=text)]
            full_text = text
        elif it.encrypted:
            sections, full_text = [], ""
        else:
            sections = textproc.split_sections(it.id, it.content, it.attachments)
            full_text = textproc.html_to_text(it.content, it.attachments)
        if not sections:
            # keep the item findable by title even when it has no readable content
            sections = [textproc.Section(section_id=f"{it.id}/intro~1", seq=0, heading="", text="")]
        textproc.find_people(sections, it.title, notebook, it.tags)
        rows = []
        for s in sections:
            signal = textproc.without_owner(s.people, owner_names)
            kind = "todo" if it.category == "todo" else ("one_on_one" if s.one_on_one else "note")
            rows.append({
                "section_id": s.section_id, "seq": s.seq, "heading": s.heading, "kind": kind, "meeting_date": mdate,
                "signal_people": signal, "people": signal, "text": s.text, "fingerprint": s.fingerprint,
                "links": textproc.section_links(s), "checklist": textproc.checklist_items(s.text),
            })
        doc = {
            "doc_id": it.id, "user_id": user, "source": "notestation", "category": it.category, "title": it.title,
            "notebook_id": notebook_id, "notebook": notebook, "tags": it.tags, "created": it.ctime,
            "modified": it.mtime, "meeting_date": mdate, "encrypted": int(it.encrypted), "text": full_text,
            "attachments": it.attachments, "todo": it.todo,
        }
        store.put_document(self.conn, doc, rows)
        if not it.encrypted:
            self._put_attached_transcripts(it, notebook, mdate, user)

    TRANSCRIPT_SUFFIXES = (".txt", ".vtt", ".srt", ".docx", ".md")

    def _put_attached_transcripts(self, it: Item, notebook: str, mdate: str, user: int) -> None:
        """Transcript files attached to a note (.txt/.vtt/.srt/.docx in a timed-cue or "Speaker: text" format) become
        transcript documents of their own: searchable, with speakers, next steps, and linked to the note."""
        from datetime import datetime as _dt
        from .collect.folder import docx_text

        for att_id, att in (it.attachments or {}).items():
            name = att.get("name") or ""
            if att.get("type") == "image" or not name.lower().endswith(self.TRANSCRIPT_SUFFIXES):
                continue
            path = self.files.attachment_file(it.id, att.get("md5") or "")
            try:
                if not path.exists() or path.stat().st_size > 5_000_000:
                    continue
                if name.lower().endswith(".docx"):
                    text = docx_text(path)
                else:
                    text = path.read_bytes().decode("utf-8-sig", errors="replace")
            except Exception as e:
                log.warning("could not read attachment %s of %s: %s", name, it.id, e)
                continue
            if not sources.looks_like_transcript(text):
                continue
            noon = _dt.fromisoformat(mdate).replace(hour=12, tzinfo=self.cfg.tz).timestamp()
            row = {"doc_id": f"{it.id}{store.ATTACHED}{att_id}", "user_id": user, "source": "notestation",
                   "kind": "transcript",
                   "title": re.sub(r"\.[A-Za-z0-9]+$", "", name).strip(), "body": text, "format": "vtt", "url": "",
                   "container": notebook or "Note Station", "people": "[]", "occurred": noon, "modified": it.mtime}
            tdoc, trows = sources.document(row, self.cfg.tz, self._names(user))
            tdoc["meeting_date"] = mdate
            for r in trows:
                r["meeting_date"] = mdate
            store.put_document(self.conn, tdoc, trows)

    def _update_people(self, touched: set[str]) -> set[str]:
        """Pass 2: tag sections that mention known people, each person's from their own names only. Returns documents
        whose people changed."""
        changed_docs = set()
        # text read from images in the section (e.g. a chat screenshot) can name people too; generated text
        # (summaries, entities) is left out, since a model can get names wrong
        ocr = {}
        for sid, text in self.conn.execute("SELECT section_id, text FROM section_enrichment WHERE enricher = 'ocr'"):
            ocr[sid] = ocr.get(sid, "") + "\n" + text
        self.conn.execute("DELETE FROM people")
        for (user,) in self.conn.execute("SELECT DISTINCT user_id FROM sections").fetchall():
            changed_docs |= self._update_people_of(user, touched, ocr)
        return changed_docs

    def _update_people_of(self, user: int, touched: set[str], ocr: dict) -> set[str]:
        names = self._names(user)
        known = set()
        for (signal,) in self.conn.execute("SELECT signal_people FROM sections WHERE user_id = ?", (user,)):
            known.update(json.loads(signal))
        known = textproc.without_owner(known, names)
        known_key = json.dumps(sorted(known))
        meta_key = "known_people" if user == OWNER else f"known_people:{user}"
        everything = store.get_meta(self.conn, meta_key) != known_key
        pattern = textproc.mention_pattern(known)
        if everything:
            rows = self.conn.execute("SELECT section_id, doc_id, heading, text, signal_people, people FROM sections "
                                     "WHERE user_id = ?", (user,))
        else:
            marks = ",".join("?" * len(touched)) or "''"
            rows = self.conn.execute(f"SELECT section_id, doc_id, heading, text, signal_people, people FROM sections "
                                     f"WHERE user_id = ? AND doc_id IN ({marks})", [user, *touched])
        changed_docs = set()
        for r in rows.fetchall():
            people = set(json.loads(r["signal_people"]))
            people |= textproc.mentioned_people(f"{r['heading']}\n{r['text']}{ocr.get(r['section_id'], '')}", pattern)
            people = textproc.without_owner(people, names)
            new = json.dumps(sorted(people))
            if new != r["people"]:
                self.conn.execute("UPDATE sections SET people = ? WHERE section_id = ?", (new, r["section_id"]))
                changed_docs.add(r["doc_id"])
        store.set_meta(self.conn, meta_key, known_key)
        counts = {}
        for (people,) in self.conn.execute("SELECT people FROM sections WHERE user_id = ?", (user,)):
            for name in json.loads(people):
                counts[name] = counts.get(name, 0) + 1
        self.conn.executemany("INSERT INTO people VALUES (?, ?, ?)", [(user, n, c) for n, c in counts.items()])
        return changed_docs

    # ------------------------------------------------------------ enrichment

    def _enrichment_snapshot_id(self) -> str:
        try:
            return (self.cfg.enrich_dir / "CURRENT").read_text().strip()
        except FileNotFoundError:
            return ""

    def _load_enrichment(self, enrich_id: str):
        if self._enrichment and self._enrichment[0] == enrich_id:
            return self._enrichment
        by_kind: dict[str, dict[str, tuple[str, dict]]] = {}
        vectors = []
        self._model_of, self._ai_models, self._ai_endpoints = {}, [], []
        self._enrich_enabled = set()
        if enrich_id:
            path = self.cfg.enrich_dir / "snapshots" / enrich_id / "annotations.db"
            try:
                src = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True)
                cols = {r[1] for r in src.execute("PRAGMA table_info(annotations)")}
                made_by = "model_id, endpoint_id" if "endpoint_id" in cols else "NULL, NULL"  # older snapshots don't say
                for enricher, key, text, data, mid, eid in src.execute(
                        f"SELECT enricher, key, text, data, {made_by} FROM annotations"):
                    by_kind.setdefault(enricher, {})[key] = (text, json.loads(data or "{}"))
                    if mid is not None:
                        self._model_of[(enricher, key)] = (mid, eid)
                if "endpoint_id" in cols:
                    self._ai_models = src.execute("SELECT id, name FROM models").fetchall()
                    self._ai_endpoints = src.execute("SELECT id, name, local FROM endpoints").fetchall()
                vectors = src.execute("SELECT key, model, vector FROM vectors").fetchall()
                row = src.execute("SELECT value FROM meta WHERE key = 'enabled'").fetchone()
                self._enrich_enabled = set(json.loads(row[0])) if row else set()
                src.close()
            except sqlite3.Error:
                log.exception("could not read enrichment snapshot %s", enrich_id)
        self._enrichment = (enrich_id, by_kind, vectors)
        return self._enrichment

    def _merge_enrichment(self, enrich_id: str, doc_ids: set[str] | None) -> set[str]:
        """Copy enrichment results onto sections. doc_ids=None means all sections. Returns documents that changed."""
        _, by_kind, vectors = self._load_enrichment(enrich_id)
        self.conn.executemany("INSERT OR REPLACE INTO ai_models VALUES (?, ?)", self._ai_models)
        self.conn.executemany("INSERT OR REPLACE INTO ai_endpoints VALUES (?, ?, ?)", self._ai_endpoints)
        mid = lambda kind, key: self._model_of.get((kind, key), (None, None))
        if doc_ids is None:
            rows = self.conn.execute("SELECT section_id, doc_id, text, enrichment_hash FROM sections").fetchall()
            self.conn.execute("DELETE FROM vectors")
            self.conn.executemany("INSERT INTO vectors VALUES (?, ?, ?)", vectors)
        elif doc_ids:
            marks = ",".join("?" * len(doc_ids))
            rows = self.conn.execute(f"SELECT section_id, doc_id, text, enrichment_hash FROM sections WHERE doc_id IN "
                                     f"({marks})", list(doc_ids)).fetchall()
        else:
            return set()
        attachments = {}
        links = {}
        for sid, url in self.conn.execute("SELECT section_id, url FROM links"):
            links.setdefault(sid, []).append(url)
        changed_docs = set()
        for r in rows:
            sid, doc_id = r["section_id"], r["doc_id"]
            parts = []
            for kind, label in (("summaries", "Summary"), ("entities", "Mentions")):
                if sid in by_kind.get(kind, {}):
                    parts.append((kind, label, by_kind[kind][sid][0], *mid(kind, sid)))
            att_ids = re.findall(r"attachment_id=([\w\-]+)", r["text"])
            if att_ids:
                if doc_id not in attachments:
                    row = self.conn.execute("SELECT attachments FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
                    attachments[doc_id] = json.loads(row[0]) if row else {}
                for att_id in att_ids:
                    att = attachments[doc_id].get(att_id) or {}
                    md5 = att.get("md5")
                    for kind, label in (("ocr", "Text in image"), ("image_descriptions", "Image")):
                        if md5 and md5 in by_kind.get(kind, {}):
                            parts.append((kind, f"{label} {att.get('name', att_id)}", by_kind[kind][md5][0],
                                          *mid(kind, md5)))
            for url in dict.fromkeys(textproc.normalize_url(u) for u in links.get(sid, [])):
                if url in by_kind.get("links", {}):
                    parts.append(("links", f"Linked page {url}", by_kind["links"][url][0], *mid("links", url)))
            if doc_id in by_kind.get("next_steps", {}) and sid == self._first_section(doc_id):
                parts.append(("next_steps", "Next steps", by_kind["next_steps"][doc_id][0], *mid("next_steps", doc_id)))
            digest = hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:16] if parts else ""
            if digest != r["enrichment_hash"]:
                self.conn.execute("DELETE FROM section_enrichment WHERE section_id = ?", (sid,))
                self.conn.executemany("INSERT INTO section_enrichment (section_id, seq, enricher, label, text, "
                                      "model_id, endpoint_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                      [(sid, i, *part) for i, part in enumerate(parts)])
                self.conn.execute("UPDATE sections SET enrichment_hash = ? WHERE section_id = ?", (digest, sid))
                changed_docs.add(doc_id)
        docs = {r["doc_id"] for r in rows}
        changed_docs |= self._merge_next_steps(by_kind.get("next_steps", {}), docs)
        return changed_docs

    # ------------------------------------------------------------ sensitive content

    def _update_sensitive(self, touched: set[str], enrich_id: str, hub_id: str) -> None:
        """Scan changed documents for sensitive words, then rebuild what the web UI blurs: the model's verdict on
        those words' passages (when it read the current ones), "unchecked" until it has, and the user's own marks
        over both. The scan is redone for every document when the word list changes."""
        version = f"{sensitivity.WORDS_VERSION}.{sensitivity.CREDENTIALS_VERSION}"
        if store.get_meta(self.conn, "sensitivity_words") != version:
            self.conn.execute("DELETE FROM sensitivity_scan")
            rows = self.conn.execute("SELECT doc_id, title, text, encrypted, category, notebook FROM documents")
            store.set_meta(self.conn, "sensitivity_words", version)
        elif touched:
            marks = ",".join("?" * len(touched))
            self.conn.execute(f"DELETE FROM sensitivity_scan WHERE doc_id IN ({marks})", list(touched))
            rows = self.conn.execute(f"SELECT doc_id, title, text, encrypted, category, notebook FROM documents "
                                     f"WHERE doc_id IN ({marks})",
                                     list(touched))
        else:
            rows = []
        found = []
        for r in rows:
            if r["encrypted"]:
                continue
            if sensitivity.credentials(r["title"], r["text"]):  # any kind; no model needed
                found.append((r["doc_id"], sensitivity.CREDENTIALS))
                continue
            skip = not sensitivity.checked(r["category"], r["notebook"])
            ex = "" if skip else sensitivity.excerpt(r["title"], r["text"])
            if ex:
                found.append((r["doc_id"], sensitivity.fingerprint(r["title"], ex)))
        self.conn.executemany("INSERT OR REPLACE INTO sensitivity_scan VALUES (?, ?)", found)

        _, by_kind, _ = self._load_enrichment(enrich_id)
        # None: the check is turned off, and only the user's marks count
        checked = by_kind.get("sensitivity", {}) if "sensitivity" in self._enrich_enabled else None
        owners = dict(self.conn.execute("SELECT doc_id, user_id FROM documents"))
        out = {doc_id: ("sensitive", sensitivity.CREDENTIALS, "a token, key or password", "pattern")
               for (doc_id,) in self.conn.execute("SELECT doc_id FROM sensitivity_scan WHERE fp = ?",
                                                  (sensitivity.CREDENTIALS,))}
        if checked is not None:
            for doc_id, fp in self.conn.execute("SELECT doc_id, fp FROM sensitivity_scan WHERE fp != ?",
                                                (sensitivity.CREDENTIALS,)):
                text, data = checked.get(doc_id, ("", {}))
                if text and data.get("fp") == fp:
                    if text == "sensitive":
                        out[doc_id] = ("sensitive", data.get("category") or "unsure", data.get("reason") or "", "model")
                else:
                    out[doc_id] = ("sensitive", "unchecked", "", "words")
        for (user, doc_id), mark in sources.load_marks(self.hub_dir, hub_id).items():
            if owners.get(doc_id) != user or mark not in ("sensitive", "clear"):
                continue  # gone, or not theirs
            out[doc_id] = ("sensitive", "marked", "", "you") if mark == "sensitive" else ("clear", "", "", "you")
        self.conn.execute("DELETE FROM sensitive")
        self.conn.executemany("INSERT INTO sensitive VALUES (?, ?, ?, ?, ?, ?)",
                              [(d, owners[d], *v) for d, v in out.items() if d in owners])

    def _first_section(self, doc_id: str) -> str | None:
        row = self.conn.execute("SELECT section_id FROM sections WHERE doc_id = ? ORDER BY seq LIMIT 1",
                                (doc_id,)).fetchone()
        return row[0] if row else None

    def _merge_next_steps(self, found: dict, doc_ids: set[str]) -> set[str]:
        """Next steps extracted from meetings -> action_items rows, each tied to the transcript part its quote is in."""
        changed = set()
        for doc_id in doc_ids:
            steps = (found.get(doc_id) or ("", {}))[1].get("steps", [])
            old = [tuple(r) for r in self.conn.execute(
                "SELECT text, owner, due, quote FROM action_items WHERE doc_id = ? ORDER BY seq", (doc_id,))]
            new = [(s["text"], s.get("owner"), s.get("due"), s.get("quote", "")) for s in steps]
            if old == new:
                continue
            self.conn.execute("DELETE FROM action_items WHERE doc_id = ?", (doc_id,))
            if steps:
                sections = self.conn.execute("SELECT section_id, text FROM sections WHERE doc_id = ? ORDER BY seq",
                                             (doc_id,)).fetchall()
                for seq, st in enumerate(steps):
                    quote = " ".join((st.get("quote") or "").lower().split())[:80]
                    sid = next((r[0] for r in sections if quote and quote in " ".join(r[1].lower().split())),
                               sections[0][0] if sections else None)
                    self.conn.execute("INSERT INTO action_items VALUES (?, ?, ?, ?, ?, ?, ?)",
                                      (doc_id, seq, st["text"], st.get("owner"), st.get("due"), st.get("quote", ""), sid))
            changed.add(doc_id)
        return changed

    def _copy_blobs(self, doc_ids: set[str]) -> None:
        """Copy image attachments to published/blobs/<stored name>, once (the names are content hashes)."""
        self.blobs.mkdir(parents=True, exist_ok=True)
        os.chmod(self.blobs, 0o755)
        for doc_id in doc_ids:
            row = self.conn.execute("SELECT attachments FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not row:
                continue
            for att in json.loads(row[0]).values():
                if att.get("type") != "image":
                    continue
                for name in (att.get("md5"), att.get("thumb")):
                    if not name or (self.blobs / name).exists():
                        continue
                    src = self.files.attachment_file(doc_id, name)
                    if not src.exists():
                        continue
                    tmp = self.blobs / f".tmp-{name}"
                    shutil.copyfile(src, tmp)
                    os.chmod(tmp, 0o644)
                    os.replace(tmp, self.blobs / name)

    def heartbeat(self) -> None:
        (self.cfg.data_dir / "heartbeat").write_text(str(time.time()))


def main() -> None:
    from . import logs
    logs.setup("indexer")
    cfg = config.load()
    indexer = Indexer(cfg)
    log.info("watching %s every %.0fs", cfg.notes_dir, cfg.poll_seconds)
    while True:
        try:
            indexer.sync()
        except Exception:
            log.exception("sync failed; will retry")
        indexer.heartbeat()
        time.sleep(cfg.poll_seconds)


if __name__ == "__main__":
    main()
