"""Indexer service: keeps notes.db and the search index in step with Note Station's files and publishes snapshots.

Run: python -m notesearch.indexer
"""
import hashlib
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

from . import config, linker, sensitivity, sources, textproc
from .repos import enrich_snapshot
from .repos import notes as notes_repo
from .notestation import DEFAULT_NOTEBOOK_NAME, ROOT_SUFFIX, Item, NoteStationFiles
from .searchindex import INDEX_VERSION, TantivyNotesIndex, publish
from .users import OWNER

log = logging.getLogger("notesearch.indexer")
ATTACHED_PDFS = "1"  # a new value reads every note with an attached PDF again (once)


class Indexer:
    def __init__(self, cfg: config.Config):
        self.cfg = cfg
        self.files = NoteStationFiles(cfg.notes_dir)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = cfg.data_dir / "notes.db"
        self.index_dir = cfg.data_dir / "index"
        self._reset_if_outdated()
        self.notes = notes_repo.SqliteNotesIndex(self.db_path)  # notes.db: one transaction per sync
        # a search index of another format (e.g. new fields) is rebuilt from notes.db; notes.db itself stays
        index_outdated = self.notes.get_meta("index_version") not in (None, INDEX_VERSION)
        if index_outdated:
            shutil.rmtree(self.index_dir, ignore_errors=True)
        self.index = TantivyNotesIndex(self.index_dir)
        self._republish = False  # publish even when nothing else changed
        if index_outdated:
            started = time.monotonic()
            log.info("the search index is from version %s: rebuilding it from notes.db",
                     self.notes.get_meta("index_version"))
            self.index.rebuild(self.notes)
            self._republish = True
            log.info("search index rebuilt in %.0fs", time.monotonic() - started)
        self.notes.set_meta("schema_version", notes_repo.SCHEMA_VERSION)
        self.notes.set_meta("index_version", INDEX_VERSION)
        self.notes.commit()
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
        versions = notes_repo.stored_versions(self.db_path)
        if versions[0] != notes_repo.SCHEMA_VERSION:  # (a new search index version only rebuilds the index)
            log.info("stored data is from version %s, rebuilding from scratch", versions)
            notes_repo.remove(self.db_path)
            shutil.rmtree(self.index_dir, ignore_errors=True)

    def _names(self, user: int) -> frozenset[str]:
        """The names that mean the user themself (left out of people): OWNER_NAMES, for the owner only."""
        return self.cfg.owner_names if user == OWNER else frozenset()

    # ------------------------------------------------------------ sync

    def sync(self) -> bool:
        """Bring everything up to date. Returns True when a new snapshot was published."""
        started = time.monotonic()
        hub_id = sources.snapshot_id(self.hub_dir)
        # Note Station turned off in the hub (Settings › Sources): none of its items are read, so every one indexed
        # before is removed below like a deleted note; turned on again, they are all read again
        note_station = sources.load_settings(self.hub_dir, hub_id).get("note_station", "on") != "off"
        ids = self.files.list_ids() if note_station else []
        current = {i: self.files.signature(i) for i in ids}
        known = self.notes.item_signatures()
        changed = {i for i, sig in current.items() if known.get(i) != sig}
        pdfs_outdated = self.notes.get_meta("attached_pdfs") != ATTACHED_PDFS
        if pdfs_outdated:  # notes indexed before attached PDFs were read
            changed |= self.notes.docs_with_attachment(".pdf") & set(current)
        removed = set(known) - set(current)
        first_publish = not (self.cfg.published_dir / "CURRENT").exists()
        # hub documents (ingested items, new notes) are tracked in the same items table with category "hub"
        hub_known = self.notes.item_ids("hub")
        changed -= hub_known
        removed -= hub_known
        if note_station != (self.notes.get_meta("note_station", "on") != "off") and (changed or removed):
            log.info("Note Station turned %s: %s %d items", *(("on", "adding", len(changed)) if note_station
                                                            else ("off", "removing", len(removed))))
        hub_changed = hub_id != self.notes.get_meta("hub_snapshot", "")
        enrich_id = self._enrichment_snapshot_id()
        enrichment_changed = enrich_id != self.notes.get_meta("enrich_snapshot")
        if not changed and not removed and not first_publish and not enrichment_changed and not hub_changed                 and not self._republish and not pdfs_outdated:
            return False
        self._republish = False

        items = {i: self.files.load(i) for i in changed}
        items = {i: it for i, it in items.items() if it is not None}

        # notebooks first: a renamed notebook means its notes need updating
        renamed = set()
        for it in items.values():
            if it.category == "notebook":
                name = it.title or (DEFAULT_NOTEBOOK_NAME if it.preset else "(untitled notebook)")
                user = self.cfg.note_station_user(it.id)
                if user is None:
                    self.notes.set_item(it.id, "notebook", current[it.id], "no_user")
                    continue
                if self.notes.notebook_name(it.id) != name:
                    renamed.add(it.id)
                self.notes.save_notebook(it.id, user, name)
                self.notes.set_item(it.id, "notebook", current[it.id], "notebook")
        if renamed:
            for doc_id in self.notes.docs_in_notebooks(renamed):
                if doc_id not in items and (it := self.files.load(doc_id)):
                    items[doc_id] = it
        notebooks = self.notes.notebook_names()

        touched = set()
        for it in items.values():
            if it.category == "notebook":
                continue
            touched |= self.notes.attached_ids(it.id)  # attached transcripts are re-created with the note
            if self.cfg.note_station_user(it.id) is None:  # an account no user was given (NOTE_STATION_USERS)
                self.notes.delete_document(it.id)
                self.notes.set_item(it.id, it.category, current.get(it.id), "no_user")
            elif it.recycled:
                self.notes.delete_document(it.id)
                self.notes.set_item(it.id, it.category, current.get(it.id), "trashed")
            else:
                self._put(it, notebooks)
                self.notes.set_item(it.id, it.category, current.get(it.id), "indexed")
            touched.add(it.id)
            touched |= self.notes.attached_ids(it.id)
        for item_id in removed:
            touched |= self.notes.attached_ids(item_id)
            self.notes.delete_item(item_id)
        if hub_changed:
            hub_touched, hub_removed = self._sync_hub(hub_id)
            touched |= hub_touched
            removed |= hub_removed
            self.notes.set_meta("hub_snapshot", hub_id)

        # enrichment first: names read from screenshots (OCR) count as mentions in the people pass
        touched |= self._merge_enrichment(enrich_id, None if enrichment_changed else touched - removed)
        touched |= self._update_people(touched)
        try:
            changed_links = linker.link_all(self.notes, sources.load_overrides(self.hub_dir, hub_id), self.cfg.owner_names)
            if changed_links:
                log.info("transcript links changed for %d documents", len(changed_links))
        except Exception:
            log.exception("linking transcripts to notes failed; keeping the previous links")
        try:
            self._update_sensitive(touched - removed, enrich_id, hub_id)
        except Exception:
            log.exception("updating sensitive documents failed; keeping the previous ones")
        self.notes.set_meta("enrich_snapshot", enrich_id)
        self.notes.set_meta("attached_pdfs", ATTACHED_PDFS)
        self.notes.set_meta("note_station", "on" if note_station else "off")
        self.notes.commit()

        self.index.update(self.notes, touched - removed, removed)
        self.index.collect_garbage()
        self._copy_blobs(touched - removed)
        snap = publish(self.index, self.notes, self.cfg.published_dir)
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
        known = self.notes.hub_signatures()
        touched, removed = set(), set(known) - set(docs)
        for doc_id in removed:
            touched |= self.notes.attached_ids(doc_id)  # a note's PDFs and transcripts leave search with it
            self.notes.delete_item(doc_id)
        for doc_id, row in docs.items():
            # an HTML item's text depends on the converter too: a new conversion indexes it again
            sig = row["signature"] + (f"|html{textproc.HTML_TEXT_VERSION}" if row["format"] == "html" else "")
            if "thread" in row.keys() and row["thread"]:
                sig += "|thread"  # chats published before threads existed are read again once, to get theirs
            note = sources.is_note(row)
            if note:
                sig += f"|note{sources.NOTE_VERSION}"
            if known.get(doc_id) == sig:
                continue
            user = row["user_id"] if "user_id" in row.keys() else OWNER
            doc, rows = sources.document(row, self.cfg.tz, self._names(user))
            if note:
                touched |= self.notes.attached_ids(doc_id)  # re-created below from its current files
                self.notes.delete_document(doc_id)
            self.notes.put_document(doc, rows)
            if note:
                it = SimpleNamespace(id=doc_id, attachments=doc["attachments"], mtime=row["modified"])
                self._put_attached_transcripts(it, row["container"], doc["meeting_date"], user, "notes")
                self._put_attached_pdfs(it, row["container"], doc["meeting_date"], user, "notes")
                touched |= self.notes.attached_ids(doc_id)
            self.notes.set_item(doc_id, "hub", sig, "indexed")
            touched.add(doc_id)
        if touched or removed:
            log.info("hub snapshot %s: %d documents added or changed, %d removed", hub_id, len(touched), len(removed))
        return touched, removed

    def _attachment_file(self, doc_id: str, name: str) -> Path:
        """Where a note's attached file is: published by the hub (Notes tab), or in Note Station's folder."""
        published = self.hub_dir / "files" / name
        return published if name and published.exists() else self.files.attachment_file(doc_id, name)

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
        self.notes.put_document(doc, rows)
        if not it.encrypted:
            self._put_attached_transcripts(it, notebook, mdate, user)
            self._put_attached_pdfs(it, notebook, mdate, user)

    TRANSCRIPT_SUFFIXES = (".txt", ".vtt", ".srt", ".docx", ".md")

    def _put_attached_transcripts(self, it, notebook: str, mdate: str, user: int, source: str = "notestation") -> None:
        """Transcript files attached to a note (.txt/.vtt/.srt/.docx in a timed-cue or "Speaker: text" format) become
        transcript documents of their own: searchable, with speakers, next steps, and linked to the note."""
        from datetime import datetime as _dt
        from .collect.folder import docx_text

        for att_id, att in (it.attachments or {}).items():
            name = att.get("name") or ""
            if att.get("type") == "image" or not name.lower().endswith(self.TRANSCRIPT_SUFFIXES):
                continue
            path = self._attachment_file(it.id, att.get("md5") or "")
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
            row = {"doc_id": f"{it.id}{notes_repo.ATTACHED}{att_id}", "user_id": user, "source": source,
                   "kind": "transcript",
                   "title": re.sub(r"\.[A-Za-z0-9]+$", "", name).strip(), "body": text, "format": "vtt", "url": "",
                   "container": notebook or ("Notes" if source == "notes" else "Note Station"), "people": "[]",
                   "occurred": noon, "modified": it.mtime}
            tdoc, trows = sources.document(row, self.cfg.tz, self._names(user))
            tdoc["meeting_date"] = mdate
            for r in trows:
                r["meeting_date"] = mdate
            self.notes.put_document(tdoc, trows)

    def _put_attached_pdfs(self, it, notebook: str, mdate: str, user: int, source: str = "notestation") -> None:
        """PDFs attached to a note become documents of their own: their text, one section per page, so a search finds
        what is inside them. No OCR: a scanned PDF has no text and is left out. Re-read whenever the note changes."""
        from datetime import datetime as _dt
        from . import pdftext

        for att_id, att in (it.attachments or {}).items():
            name = att.get("name") or ""
            if att.get("type") == "image" or not name.lower().endswith(".pdf"):
                continue
            path = self._attachment_file(it.id, att.get("md5") or "")
            try:
                if not path.exists():
                    continue
                body = pdftext.to_markdown(pdftext.pages(path))
            except (OSError, pdftext.PdfError) as e:
                log.warning("could not read PDF %s of %s: %s", name, it.id, e)
                continue
            if not body:
                continue  # a scan: no text to search
            noon = _dt.fromisoformat(mdate).replace(hour=12, tzinfo=self.cfg.tz).timestamp()
            row = {"doc_id": f"{it.id}{notes_repo.ATTACHED}{att_id}", "user_id": user, "source": source,
                   "kind": "document", "title": re.sub(r"\.pdf$", "", name, flags=re.I).strip() or name,
                   "body": body, "format": "markdown", "url": "",
                   "container": notebook or ("Notes" if source == "notes" else "Note Station"), "people": "[]", "occurred": noon, "modified": it.mtime}
            pdoc, prows = sources.document(row, self.cfg.tz, self._names(user))
            pdoc["meeting_date"] = mdate
            for r in prows:
                r["meeting_date"] = mdate
            self.notes.put_document(pdoc, prows)

    def _update_people(self, touched: set[str]) -> set[str]:
        """Pass 2: tag sections that mention known people, each person's from their own names only. Returns documents
        whose people changed."""
        changed_docs = set()
        # text read from images in the section (e.g. a chat screenshot) can name people too; generated text
        # (summaries, entities) is left out, since a model can get names wrong
        ocr = self.notes.ocr_texts()
        self.notes.replace_people(None, {})
        for user in self.notes.section_users():
            changed_docs |= self._update_people_of(user, touched, ocr)
        return changed_docs

    def _update_people_of(self, user: int, touched: set[str], ocr: dict) -> set[str]:
        names = self._names(user)
        known = set()
        for signal in self.notes.signal_people(user):
            known.update(signal)
        known = textproc.without_owner(known, names)
        known_key = json.dumps(sorted(known))
        meta_key = "known_people" if user == OWNER else f"known_people:{user}"
        everything = self.notes.get_meta(meta_key) != known_key
        pattern = textproc.mention_pattern(known)
        rows = self.notes.sections_for_people(user, None if everything else touched)
        changed_docs = set()
        for r in rows:
            people = set(json.loads(r["signal_people"]))
            people |= textproc.mentioned_people(f"{r['heading']}\n{r['text']}{ocr.get(r['section_id'], '')}", pattern)
            people = textproc.without_owner(people, names)
            if json.dumps(sorted(people)) != r["people"]:
                self.notes.set_section_people(r["section_id"], sorted(people))
                changed_docs.add(r["doc_id"])
        self.notes.set_meta(meta_key, known_key)
        counts = {}
        for people in self.notes.people_lists(user):
            for name in people:
                counts[name] = counts.get(name, 0) + 1
        self.notes.replace_people(user, counts)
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
                snap = enrich_snapshot.read(path)
                for enricher, key, text, data, mid, eid in snap["annotations"]:
                    by_kind.setdefault(enricher, {})[key] = (text, json.loads(data or "{}"))
                    if mid is not None:
                        self._model_of[(enricher, key)] = (mid, eid)
                self._ai_models, self._ai_endpoints = snap["models"], snap["endpoints"]
                vectors, self._enrich_enabled = snap["vectors"], snap["enabled"]
            except enrich_snapshot.SnapshotError:
                log.exception("could not read enrichment snapshot %s", enrich_id)
        self._enrichment = (enrich_id, by_kind, vectors)
        return self._enrichment

    def _merge_enrichment(self, enrich_id: str, doc_ids: set[str] | None) -> set[str]:
        """Copy enrichment results onto sections. doc_ids=None means all sections. Returns documents that changed."""
        _, by_kind, vectors = self._load_enrichment(enrich_id)
        self.notes.save_ai_models(self._ai_models, self._ai_endpoints)
        mid = lambda kind, key: self._model_of.get((kind, key), (None, None))
        if doc_ids is None:
            rows = self.notes.sections_for_enrichment()
            self.notes.replace_vectors(vectors)
        elif doc_ids:
            rows = self.notes.sections_for_enrichment(doc_ids)
        else:
            return set()
        attachments = {}
        links = {}
        for sid, url in self.notes.section_links():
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
                    attachments[doc_id] = self.notes.attachments(doc_id)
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
                self.notes.set_section_enrichment(sid, parts, digest)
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
        if self.notes.get_meta("sensitivity_words") != version:
            rows = self.notes.docs_for_scan()  # all, from scratch
            self.notes.set_meta("sensitivity_words", version)
        else:
            rows = self.notes.docs_for_scan(touched)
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
        self.notes.save_scan(found)

        _, by_kind, _ = self._load_enrichment(enrich_id)
        # None: the check is turned off, and only the user's marks count
        checked = by_kind.get("sensitivity", {}) if "sensitivity" in self._enrich_enabled else None
        owners = self.notes.doc_owners()
        out = {doc_id: ("sensitive", sensitivity.CREDENTIALS, "a token, key or password", "pattern")
               for doc_id, _fp in self.notes.scanned(sensitivity.CREDENTIALS, same=True)}
        if checked is not None:
            for doc_id, fp in self.notes.scanned(sensitivity.CREDENTIALS, same=False):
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
        self.notes.replace_sensitive([(d, owners[d], *v) for d, v in out.items() if d in owners])

    def _first_section(self, doc_id: str) -> str | None:
        return self.notes.first_section(doc_id)

    def _merge_next_steps(self, found: dict, doc_ids: set[str]) -> set[str]:
        """Next steps extracted from meetings -> action_items rows, each tied to the transcript part its quote is in."""
        changed = set()
        for doc_id in doc_ids:
            steps = (found.get(doc_id) or ("", {}))[1].get("steps", [])
            old = self.notes.action_items(doc_id)
            new = [(s["text"], s.get("owner"), s.get("due"), s.get("quote", "")) for s in steps]
            if old == new:
                continue
            rows = []
            if steps:
                sections = self.notes.section_texts(doc_id)
                for seq, st in enumerate(steps):
                    quote = " ".join((st.get("quote") or "").lower().split())[:80]
                    sid = next((r[0] for r in sections if quote and quote in " ".join(r[1].lower().split())),
                               sections[0][0] if sections else None)
                    rows.append((seq, st["text"], st.get("owner"), st.get("due"), st.get("quote", ""), sid))
            self.notes.replace_action_items(doc_id, rows)
            changed.add(doc_id)
        return changed

    def _copy_blobs(self, doc_ids: set[str]) -> None:
        """Copy image attachments to published/blobs/<stored name>, once (the names are content hashes)."""
        self.blobs.mkdir(parents=True, exist_ok=True)
        os.chmod(self.blobs, 0o755)
        for doc_id in doc_ids:
            if not self.notes.has_document(doc_id):
                continue
            for att in self.notes.attachments(doc_id).values():
                if att.get("type") != "image":
                    continue
                for name in (att.get("md5"), att.get("thumb")):
                    if not name or (self.blobs / name).exists():
                        continue
                    src = self._attachment_file(doc_id, name)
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
