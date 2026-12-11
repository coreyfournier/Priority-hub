"""A published copy of notes.db, read by the search server (core.py, web.py) and the enricher (its inputs).

Open one with Snapshot.notes() (searchindex.py) and use it in a with block, which closes it. Every read is for one
person where the data is a person's; rows come back as dicts (or plain tuples where noted)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Protocol


class NotesSnapshotRepository(Protocol):
    # search
    def vectors(self, user: int) -> list[tuple]: ...  # (section id, model, vector bytes)
    def thread_docs(self, user: int, thread: str) -> list[str]: ...
    def summary(self, section_id: str) -> dict | None: ...  # text, name (model), local
    def thread_of(self, doc_id: str) -> str: ...
    # reading
    def document(self, doc_id: str, user: int) -> dict | None: ...
    def sections(self, doc_id: str) -> list[dict]: ...
    def links(self, doc_id: str) -> list[dict]: ...
    def enrichment(self, doc_id: str) -> list[dict]: ...
    def sections_on(self, user: int, day: str) -> list[dict]: ...
    def sensitive(self, user: int) -> list[dict]: ...
    def recent(self, user: int, limit: int, offset: int) -> list[dict]: ...
    def people(self, user: int, limit: int) -> list[dict]: ...
    def notebooks(self, user: int) -> list[dict]: ...
    def counts(self, user: int) -> dict: ...
    # to-dos and next steps
    def checklist(self, user: int) -> list[dict]: ...
    def open_checklist(self, user: int, person: str | None, notebook: str | None) -> list[dict]: ...
    def open_todos(self, user: int, person: str | None, start: str | None, end: str | None, limit: int) -> list[dict]: ...
    def action_items(self, user: int, since: str | None, owner: str | None, note_id: str | None) -> list[dict]: ...
    # transcript links
    def links_of_transcript(self, doc_id: str, user: int) -> list[dict]: ...
    def links_of_note(self, doc_id: str, user: int) -> list[dict]: ...
    def steps_of(self, doc_id: str) -> list[dict]: ...
    def checklist_text(self, section_id: str) -> str: ...
    def section_title(self, section_id: str, user: int) -> dict | None: ...
    def note_sections(self, doc_id: str, user: int) -> list[tuple]: ...
    def note_sections_between(self, user: int, start: str, end: str) -> list[tuple]: ...
    # the enricher's inputs
    def input_owners(self) -> list[tuple]: ...  # (doc id, user, attachments JSON) and (section id, user, None)
    def sections_with_titles(self, min_chars: int) -> list[dict]: ...
    def all_attachments(self) -> list[dict]: ...
    def link_urls(self) -> list[str]: ...
    def meetings_with_text(self, min_chars: int) -> list[dict]: ...
    def notes_since(self, day: str, min_chars: int) -> list[dict]: ...
    def readable_documents(self) -> list[dict]: ...


class SqliteNotesSnapshot:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row

    @classmethod
    def on(cls, conn: sqlite3.Connection) -> "SqliteNotesSnapshot":
        """Over an open connection (tests build small databases in memory)."""
        self = cls.__new__(cls)
        conn.row_factory = sqlite3.Row
        self.conn = conn
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.conn.close()
        return False

    def _rows(self, sql, args=()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def _row(self, sql, args=()) -> dict | None:
        r = self.conn.execute(sql, args).fetchone()
        return dict(r) if r else None

    # ---- search

    def vectors(self, user: int) -> list[tuple]:
        return [tuple(r) for r in self.conn.execute("SELECT v.section_id, v.model, v.vector FROM vectors v JOIN "
                                                    "sections s USING (section_id) WHERE s.user_id = ?", (user,))]

    def thread_docs(self, user: int, thread: str) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT doc_id FROM documents WHERE user_id = ? AND thread = ?",
                                                (user, thread))]

    def summary(self, section_id: str) -> dict | None:
        return self._row("SELECT e.text, m.name, p.local FROM section_enrichment e LEFT JOIN ai_models m USING "
                         "(model_id) LEFT JOIN ai_endpoints p USING (endpoint_id) WHERE e.section_id = ? AND "
                         "e.enricher = 'summaries'", (section_id,))

    def thread_of(self, doc_id: str) -> str:
        r = self.conn.execute("SELECT thread FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
        return r[0] if r else ""

    # ---- reading

    def document(self, doc_id: str, user: int) -> dict | None:
        return self._row("SELECT * FROM documents WHERE doc_id = ? AND user_id = ?", (doc_id, user))

    def sections(self, doc_id: str) -> list[dict]:
        return self._rows("SELECT * FROM sections WHERE doc_id = ? ORDER BY seq", (doc_id,))

    def links(self, doc_id: str) -> list[dict]:
        return self._rows("SELECT DISTINCT l.url, l.label FROM links l JOIN sections s USING (section_id) "
                          "WHERE s.doc_id = ?", (doc_id,))

    def enrichment(self, doc_id: str) -> list[dict]:
        return self._rows("SELECT e.section_id, e.enricher, e.label, e.text, s.heading, m.name AS model, p.local "
                          "FROM section_enrichment e JOIN sections s USING (section_id) LEFT JOIN ai_models m "
                          "USING (model_id) LEFT JOIN ai_endpoints p USING (endpoint_id) WHERE s.doc_id = ? "
                          "ORDER BY s.seq, e.seq", (doc_id,))

    def sections_on(self, user: int, day: str) -> list[dict]:
        return self._rows("SELECT d.doc_id, d.title, d.notebook, s.section_id, s.heading, s.kind, s.people FROM "
                          "sections s JOIN documents d USING (doc_id) WHERE d.user_id = ? AND s.meeting_date = ? "
                          "ORDER BY d.title, s.seq", (user, day))

    def sensitive(self, user: int) -> list[dict]:
        try:
            return self._rows("SELECT doc_id, state, category, reason, by FROM sensitive WHERE user_id = ?", (user,))
        except sqlite3.OperationalError:
            return []  # a snapshot from before sensitivity

    def recent(self, user: int, limit: int, offset: int) -> list[dict]:
        return self._rows("SELECT doc_id, title, notebook, modified, meeting_date, category, substr(text, 1, 200) AS "
                          "preview FROM documents WHERE user_id = ? ORDER BY modified DESC LIMIT ? OFFSET ?",
                          (user, limit, offset))

    def people(self, user: int, limit: int) -> list[dict]:
        return self._rows("SELECT name, sections FROM people WHERE user_id = ? ORDER BY sections DESC, name LIMIT ?",
                          (user, limit))

    def notebooks(self, user: int) -> list[dict]:
        return self._rows("SELECT n.name, count(d.doc_id) AS notes FROM notebooks n LEFT JOIN documents d "
                          "ON d.notebook_id = n.notebook_id AND d.user_id = n.user_id WHERE n.user_id = ? "
                          "GROUP BY n.notebook_id ORDER BY lower(n.name)", (user,))

    def counts(self, user: int) -> dict:
        count = lambda sql: self.conn.execute(sql, (user,)).fetchone()[0]
        return {"notes": count("SELECT count(*) FROM documents WHERE user_id = ?"),
                "sections": count("SELECT count(*) FROM sections WHERE user_id = ?"),
                "with_meaning_search": count("SELECT count(*) FROM vectors JOIN sections USING (section_id) "
                                             "WHERE user_id = ?"),
                "enrichment": {r[0]: r[1] for r in self.conn.execute(
                    "SELECT e.enricher, count(*) FROM section_enrichment e JOIN sections s USING (section_id) "
                    "WHERE s.user_id = ? GROUP BY e.enricher", (user,))}}

    # ---- to-dos and next steps

    def checklist(self, user: int) -> list[dict]:
        return self._rows("SELECT c.text, c.done, s.meeting_date, s.section_id FROM checklist c JOIN sections s "
                          "USING (section_id) WHERE s.user_id = ?", (user,))

    def open_checklist(self, user: int, person: str | None, notebook: str | None) -> list[dict]:
        where, args = ["s.user_id = ?"], [user]
        if person:
            where.append("s.people LIKE ?")
            args.append(f"%{person.strip()}%")
        if notebook:
            where.append("lower(d.notebook) = lower(?)")
            args.append(notebook.strip())
        return self._rows(f"SELECT c.text, s.meeting_date, s.heading, s.section_id, d.title, d.doc_id FROM checklist c "
                          f"JOIN sections s USING (section_id) JOIN documents d USING (doc_id) WHERE c.done = 0 AND "
                          f"{' AND '.join(where)} ORDER BY s.meeting_date DESC, s.seq, c.seq", args)

    def open_todos(self, user: int, person: str | None, start: str | None, end: str | None, limit: int) -> list[dict]:
        where, args = ["d.user_id = ?", "d.category = 'todo'", "json_extract(d.todo, '$.done') = 0"], [user]
        if person:
            where.append("s.people LIKE ?")
            args.append(f"%{person.strip()}%")
        if start:
            where.append("d.meeting_date >= ?")
            args.append(start)
        if end:
            where.append("d.meeting_date < ?")
            args.append(end)
        return self._rows(f"SELECT DISTINCT d.title, d.meeting_date, d.doc_id, json_extract(d.todo, '$.due_date') AS due "
                          f"FROM documents d JOIN sections s USING (doc_id) WHERE {' AND '.join(where)} "
                          f"ORDER BY d.meeting_date DESC LIMIT ?", (*args, limit))

    def action_items(self, user: int, since: str | None, owner: str | None, note_id: str | None) -> list[dict]:
        where, args = ["d.user_id = ?"], [user]
        if since:
            where.append("d.meeting_date >= ?")
            args.append(since)
        if owner:
            where.append("lower(a.owner) LIKE ?")
            args.append(f"%{owner.strip().lower()}%")
        if note_id:
            where.append("a.doc_id = ?")
            args.append(note_id)
        try:
            return self._rows(f"SELECT a.doc_id, a.seq, a.text, a.owner, a.due, a.quote, a.section_id, d.title, "
                              f"d.meeting_date, d.category, d.source, d.url FROM action_items a JOIN documents d USING "
                              f"(doc_id) WHERE {' AND '.join(where)} ORDER BY d.meeting_date DESC, a.doc_id, a.seq", args)
        except sqlite3.Error:
            return []  # an index from before next steps existed

    # ---- transcript links

    def links_of_transcript(self, doc_id: str, user: int) -> list[dict]:
        return self._rows("SELECT l.*, s.heading, s.text AS stext, d.doc_id AS note_id, d.title AS note_title, "
                          "s.meeting_date FROM transcript_links l JOIN sections s USING (section_id) JOIN documents d "
                          "ON d.doc_id = s.doc_id WHERE l.transcript_id = ? AND s.user_id = ? ORDER BY l.score DESC",
                          (doc_id, user))

    def links_of_note(self, doc_id: str, user: int) -> list[dict]:
        return self._rows("SELECT l.*, s.heading, s.text AS stext, t.title AS transcript_title, t.meeting_date FROM "
                          "transcript_links l JOIN sections s USING (section_id) JOIN documents t ON t.doc_id = "
                          "l.transcript_id WHERE s.doc_id = ? AND t.user_id = ? ORDER BY l.score DESC", (doc_id, user))

    def steps_of(self, doc_id: str) -> list[dict]:
        return self._rows("SELECT text, owner, due FROM action_items WHERE doc_id = ? ORDER BY seq", (doc_id,))

    def checklist_text(self, section_id: str) -> str:
        return " ".join(r[0] for r in self.conn.execute("SELECT text FROM checklist WHERE section_id = ?", (section_id,)))

    def section_title(self, section_id: str, user: int) -> dict | None:
        return self._row("SELECT s.heading, d.title FROM sections s JOIN documents d USING (doc_id) "
                         "WHERE s.section_id = ? AND d.user_id = ?", (section_id, user))

    def note_sections(self, doc_id: str, user: int) -> list[tuple]:
        return [tuple(r) for r in self.conn.execute(
            "SELECT s.section_id, s.heading, d.title, s.meeting_date FROM sections s JOIN documents d USING (doc_id) "
            "WHERE s.doc_id = ? AND d.user_id = ? ORDER BY s.seq", (doc_id, user))]

    def note_sections_between(self, user: int, start: str, end: str) -> list[tuple]:
        return [tuple(r) for r in self.conn.execute(
            "SELECT s.section_id, s.heading, d.title, s.meeting_date FROM sections s JOIN documents d USING (doc_id) "
            "WHERE d.user_id = ? AND d.category = 'note' AND s.meeting_date BETWEEN ? AND ? ORDER BY "
            "s.meeting_date, d.title, s.seq", (user, start, end))]

    # ---- the enricher's inputs

    def input_owners(self) -> list[tuple]:
        return ([tuple(r) for r in self.conn.execute("SELECT doc_id, user_id, attachments FROM documents")]
                + [(r[0], r[1], None) for r in self.conn.execute("SELECT section_id, user_id FROM sections")])

    def sections_with_titles(self, min_chars: int) -> list[dict]:
        return self._rows("SELECT s.section_id, s.heading, s.text, s.fingerprint, d.title FROM sections s JOIN "
                          "documents d USING (doc_id) WHERE length(s.text) >= ? ORDER BY d.modified DESC, s.seq",
                          (min_chars,))

    def all_attachments(self) -> list[dict]:
        return [json.loads(r[0]) for r in self.conn.execute("SELECT attachments FROM documents WHERE attachments != '{}'")]

    def link_urls(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT DISTINCT url FROM links")]

    def meetings_with_text(self, min_chars: int) -> list[dict]:
        return self._rows("SELECT doc_id, title, text, category, meeting_date FROM documents WHERE category IN "
                          "('transcript', 'meeting') AND length(text) >= ?", (min_chars,))

    def notes_since(self, day: str, min_chars: int) -> list[dict]:
        return self._rows("SELECT doc_id, title, text, meeting_date FROM documents WHERE category = 'note' AND "
                          "meeting_date >= ? AND length(text) >= ?", (day, min_chars))

    def readable_documents(self) -> list[dict]:
        return self._rows("SELECT doc_id, title, text, category, notebook FROM documents WHERE encrypted = 0 "
                          "ORDER BY modified DESC")
