"""Query layer over the published NoteSearch snapshot, shared by the MCP server, the REST API and the web UI.

Every function returns plain data (dicts and lists) and raises QueryError for bad input or missing items; the
callers turn that into MCP text, JSON or HTTP status codes.

Every function takes user= (required, keyword only): the person asking. Only their documents are searched, read or
listed; anyone else's are "not found".
"""
import json
import logging
import os
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from html import unescape

import tantivy

from . import config
from .searchindex import FIELD_BOOSTS, SCHEMA, TEXT_FIELDS, SnapshotReader, day
from .users import OWNER

log = logging.getLogger("notesearch.core")
cfg = config.load()
reader = SnapshotReader(cfg.published_dir, cfg.local_dir)
LONG_NOTE_CHARS = 20000
SEMANTIC_CANDIDATES = 50
# bge-small: related sections score about 0.65-0.8, unrelated ones up to about 0.6
SEMANTIC_MIN_SCORE = float(os.environ.get("SEMANTIC_MIN_SCORE", "0.62"))
RRF_K = 60
_vectors: dict[int, dict] = {}  # user -> {"snapshot", "ids", "matrix", "model"}

# Common English words, dropped from plain-language queries so they don't match nearly every section
STOPWORDS = set("""a about above after again against all am an and any are as at be because been before being below
between both but by can could did do does doing down during each few for from further had has have having he her here
hers him his how i if in into is it its itself just me more most my no nor not of off on once only or other our ours
out over own same she should so some such than that the their them then there these they this those through to too
under until up very was we were what when where which while who whom why will with would you your yours""".split())
_OPERATORS = re.compile(r'["()*:^~]|\b(AND|OR|NOT)\b')
_URL = re.compile(r"https?://\S+")
# section kinds: Note Station notes and to-dos, plus documents from the hub (ingested sources and new notes)
KINDS = ("note", "one_on_one", "todo", "email", "chat", "meeting", "transcript", "page", "work_item", "pull_request",
         "document", "action_note")


class QueryError(Exception):
    """Bad input (status 400), something that does not exist (404) or an index that is not ready (503)."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- helpers

def snapshot():
    snap = reader.current()
    if snap is None:
        raise QueryError("The note index is still being built. Try again in a minute.", 503)
    return snap


def parse_date(value: str | None, name: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise QueryError(f"{name} must be a date like 2026-12-01, not {value!r}.")


def fmt_time(epoch) -> str:
    return datetime.fromtimestamp(epoch or 0, cfg.tz).strftime("%Y-%m-%d %H:%M") if epoch else "unknown"


def today() -> date:
    return datetime.now(cfg.tz).date()


def _quote(text: str) -> str:
    return '"' + text.replace("\\", " ").replace('"', " ").strip() + '"'


def keywords(text: str) -> str:
    """Drop common words from a plain-language query; leave queries with quotes or operators untouched."""
    if _OPERATORS.search(text):
        return text
    words = re.findall(r"[\w'.\-]+", text)
    kept = [w for w in words if w.lower() not in STOPWORDS]
    return " ".join(kept) if kept else text


def _vector_matrix(snap, user: int):
    """(section ids, normalized matrix, model) of the user's sections for meaning-based search, or None when there
    are no vectors."""
    v = _vectors.get(user)
    if v is None or v["snapshot"] != snap.id:
        import numpy as np
        with snap.db() as db:
            rows = db.execute("SELECT v.section_id, v.model, v.vector FROM vectors v JOIN sections s "
                              "USING (section_id) WHERE s.user_id = ?", (user,)).fetchall()
        v = _vectors[user] = {"snapshot": snap.id, "ids": [r[0] for r in rows], "model": rows[0][1] if rows else None,
                              "matrix": np.vstack([np.frombuffer(r[2], dtype=np.float32) for r in rows]) if rows else None}
    if v["matrix"] is None:
        return None
    return v["ids"], v["matrix"], v["model"]


def _semantic(snap, text: str, user: int) -> list[str]:
    """The user's section ids closest in meaning to the text, best first."""
    vm = _vector_matrix(snap, user)
    if not vm:
        return []
    ids, matrix, model = vm
    try:
        from . import embedding
        q = embedding.embed_query(text, model)
    except Exception:
        log.exception("query embedding failed; using word search only")
        return []
    import numpy as np
    scores = matrix @ q
    top = np.argsort(-scores)[:SEMANTIC_CANDIDATES]
    return [ids[i] for i in top if scores[i] >= SEMANTIC_MIN_SCORE]


def _text_query(index, query: str, fuzzy: bool):
    kwargs = {"field_boosts": FIELD_BOOSTS}
    if fuzzy:
        kwargs["fuzzy_fields"] = {f: (False, 1, True) for f in TEXT_FIELDS}
    try:
        return index.parse_query(query, TEXT_FIELDS, **kwargs)
    except ValueError:
        q, _errors = index.parse_query_lenient(query, TEXT_FIELDS, **kwargs)
        return q


def _phrase_query(index, query: str):
    """Sections where neighbouring query words appear side by side ("operating model"), or None.

    Words are otherwise matched one by one, so a common word ("model") in a short heading can outscore the exact
    phrase in a long text, e.g. text read from a screenshot. Phrase matches therefore get a ranking of their own.
    """
    words = re.findall(r"\w+", query)
    if len(words) < 2 or _OPERATORS.search(query):
        return None
    pairs = " ".join(f'"{a} {b}"' for a, b in zip(words, words[1:]))
    try:
        return index.parse_query(pairs, TEXT_FIELDS, field_boosts=FIELD_BOOSTS)
    except ValueError:
        return None


def _filters(index, person, on, after, before, notebook, kind, user: int):
    filters = [tantivy.Query.term_query(SCHEMA, "user_id", user)]  # only the user's own sections, always
    if person:
        filters.append(index.parse_query(_quote(person), ["people"]))
    start = parse_date(on, "on") or parse_date(after, "after")
    end = (parse_date(on, "on") + timedelta(days=1)) if on else parse_date(before, "before")
    if start or end:
        filters.append(tantivy.Query.range_query(
            SCHEMA, "date", tantivy.FieldType.Date,
            day(start) if start else datetime(1970, 1, 1, tzinfo=timezone.utc),
            day(end) if end else datetime(2200, 1, 1, tzinfo=timezone.utc),  # tantivy dates end in 2262
            include_lower=True, include_upper=False))
    if notebook:
        filters.append(index.parse_query(_quote(notebook), ["notebook"]))
    if kind:
        if kind not in KINDS:
            raise QueryError(f"kind must be one of: {', '.join(KINDS)}.")
        filters.append(tantivy.Query.term_query(SCHEMA, "kind", kind))
    return filters


def _combine(parts):
    parts = [p for p in parts if p is not None]
    if not parts:
        return tantivy.Query.all_query()
    if len(parts) == 1:
        return parts[0]
    return tantivy.Query.boolean_query([(tantivy.Occur.Must, p) for p in parts])


def _snippet_from(searcher, query, doc, field: str) -> str:
    try:
        gen = tantivy.SnippetGenerator.create(searcher, query, SCHEMA, field)
        gen.set_max_num_chars(240)
        return gen.snippet_from_doc(doc).to_html()
    except Exception:
        return ""


def _snippet(searcher, query, doc) -> tuple[str, str]:
    """(extract with matched words in **double asterisks**, where it came from: "note" or "enrichment").

    When the words matched only in enrichment (text read from a screenshot, a linked page, a summary), the extract
    comes from there, so the reader sees why the section matched.
    """
    html, source = _snippet_from(searcher, query, doc, "body"), "note"
    if "<b>" not in html:
        extra = _snippet_from(searcher, query, doc, "enrichment")
        if "<b>" in extra:
            html, source = extra, "enrichment"
    if not html:
        html = (doc["body"][0] if doc["body"] else "")[:240]
    html = re.sub(r"</?b>", "**", html)
    return " ".join(unescape(html).split()), source


def _people_list(value: str) -> list[str]:
    return [p.strip() for p in value.split(" | ") if p.strip()] if value else []


# ---------------------------------------------------------------- search

def search(query: str = "", person: str | None = None, on: str | None = None, after: str | None = None,
           before: str | None = None, notebook: str | None = None, kind: str | None = None,
           limit: int = 10, offset: int = 0, *, user: int, thread: str | None = None) -> dict:
    """Ranked sections: {"total": exact matches, "offset", "limit", "results": [...], "more": bool}.
    thread: only the days of one chat (a result's "thread"), so a conversation is searched on its own."""
    snap = snapshot()
    index = snap.index
    searcher = index.searcher()
    limit = max(1, min(int(limit), 50))
    offset = max(0, int(offset))
    filters = _filters(index, person, on, after, before, notebook, kind, user)
    if thread:
        with snap.db() as db:
            days = [r[0] for r in db.execute("SELECT doc_id FROM documents WHERE user_id = ? AND thread = ?",
                                             (user, thread))]
        # a chat is one document per day: its days are its documents (none: nothing matches)
        filters.append(tantivy.Query.term_set_query(SCHEMA, "doc_id", days or ["(no such chat)"]))
    text = (query or "").strip()
    needed = offset + limit + 1  # one extra tells us whether there is a next page
    semantic_ids = _semantic(snap, text, user) if text else []
    text = keywords(text) if text else text

    def collect(want):
        if not text:
            result = searcher.search(_combine(filters), want, count=True, order_by_field="date",
                                     order=tantivy.Order.Desc)
            candidates = [(addr, "") for _score, addr in result.hits]
            return candidates, result.count, _combine(filters), len(result.hits) < want
        exact_q = _combine([_text_query(index, text, fuzzy=False), *filters])
        result = searcher.search(exact_q, want, count=True)
        exact = [(searcher.doc(addr)["section_id"][0], addr) for _score, addr in result.hits]
        # sections with query words side by side, ranked on their own (a subset of the word matches)
        phrase = []
        phrase_q = _phrase_query(index, text)
        if phrase_q is not None:
            phrase = [(searcher.doc(a)["section_id"][0], a)
                      for _s, a in searcher.search(_combine([phrase_q, *filters]), want).hits]
        # meaning-based matches, restricted to the same filters
        meaning = []
        close = semantic_ids[:want]
        if close:
            allowed_q = _combine([tantivy.Query.term_set_query(SCHEMA, "section_id", close), *filters])
            found = {searcher.doc(a)["section_id"][0]: a for _s, a in searcher.search(allowed_q, len(close)).hits}
            meaning = [(sid, found[sid]) for sid in close if sid in found]
        # reciprocal rank fusion of the word, phrase and meaning rankings
        scores, addrs = {}, {}
        for ranking in (exact, phrase, meaning):
            for rank, (sid, addr) in enumerate(ranking):
                scores[sid] = scores.get(sid, 0) + 1 / (RRF_K + rank)
                addrs[sid] = addr
        exact_ids = {sid for sid, _ in exact} | {sid for sid, _ in phrase}
        candidates = [(addrs[sid], "" if sid in exact_ids else "related meaning")
                      for sid in sorted(scores, key=scores.get, reverse=True)]
        # then close-spelling matches
        fuzzy_q = _combine([_text_query(index, text, fuzzy=True), *filters])
        fuzzy = searcher.search(fuzzy_q, want, count=False).hits
        candidates += [(addr, "close spelling") for _s, addr in fuzzy
                       if searcher.doc(addr)["section_id"][0] not in scores]
        exhausted = len(result.hits) < want and len(fuzzy) < want
        return candidates, result.count, exact_q if result.hits else fuzzy_q, exhausted

    want = needed * 4
    while True:
        candidates, total, q, exhausted = collect(want)
        hits, by_base = [], {}
        for addr, match in candidates:
            doc = searcher.doc(addr)
            # long sections are stored in parts; collapse parts of one section into one hit
            base = doc["section_id"][0].split(".p")[0]
            if base in by_base:
                by_base[base][2] += 1
                continue
            by_base[base] = entry = [doc, match, 0]
            hits.append(entry)
        if len(hits) >= needed or exhausted or want >= 5000:
            break
        want *= 4
    page = hits[offset:offset + limit]
    results = []
    with snap.db() as db:
        for doc, match, more in page:
            g = lambda f: doc[f][0] if doc[f] else ""
            summary = db.execute("SELECT e.text, m.name, p.local FROM section_enrichment e LEFT JOIN ai_models m "
                                 "USING (model_id) LEFT JOIN ai_endpoints p USING (endpoint_id) WHERE e.section_id = ? "
                                 "AND e.enricher = 'summaries'",
                                 (g("section_id"),)).fetchone()
            snippet, source = _snippet(searcher, q, doc)
            in_thread = db.execute("SELECT thread FROM documents WHERE doc_id = ?", (g("doc_id"),)).fetchone()
            results.append({
                "note_id": g("doc_id"), "section_id": g("section_id"), "title": g("title"), "heading": g("heading"),
                "date": f"{g('date'):%Y-%m-%d}", "notebook": g("notebook"), "kind": g("kind"),
                "people": _people_list(g("people")), "snippet": snippet, "snippet_source": source, "match": match,
                "more_parts": more, "summary": " ".join(summary[0].split()) if summary else "",
                "summary_model": _model(summary["name"], summary["local"]) if summary else None,
                "thread": in_thread[0] if in_thread else "",
            })
    return {"total": total, "offset": offset, "limit": limit, "results": results,
            "more": len(hits) > offset + limit}


# ---------------------------------------------------------------- notes

def _model(name, local) -> dict | None:
    """The AI model that made an enrichment result: {"name", "local"}; None when it wasn't recorded or wasn't AI."""
    return {"name": name, "local": bool(local)} if name else None


def note(note_id: str, *, user: int) -> dict:
    """A whole note: metadata, full text, sections, attachments, links and enrichment."""
    snap = snapshot()
    with snap.db() as db:
        doc = db.execute("SELECT * FROM documents WHERE doc_id = ? AND user_id = ?", (note_id, user)).fetchone()
        if not doc:
            raise QueryError(f"No note with id {note_id}.", 404)
        sections = db.execute("SELECT * FROM sections WHERE doc_id = ? ORDER BY seq", (note_id,)).fetchall()
        links = db.execute("SELECT DISTINCT l.url, l.label FROM links l JOIN sections s USING (section_id) "
                           "WHERE s.doc_id = ?", (note_id,)).fetchall()
        enrich = db.execute("SELECT e.section_id, e.enricher, e.label, e.text, s.heading, m.name AS model, p.local "
                            "FROM section_enrichment e JOIN sections s USING (section_id) LEFT JOIN ai_models m "
                            "USING (model_id) LEFT JOIN ai_endpoints p USING (endpoint_id) WHERE s.doc_id = ? "
                            "ORDER BY s.seq, e.seq",
                            (note_id,)).fetchall()
        todo = json.loads(doc["todo"])
        linked_note = None
        if todo.get("note_id"):
            row = db.execute("SELECT doc_id, title FROM documents WHERE doc_id = ? AND user_id = ?",
                             (todo["note_id"], user)).fetchone()
            linked_note = {"note_id": row["doc_id"], "title": row["title"]} if row else None
    encrypted = bool(doc["encrypted"])
    due = todo.get("due_date")
    due = due if isinstance(due, (int, float)) and due > 0 else None
    return {
        "note_id": doc["doc_id"], "title": doc["title"] or "", "notebook": doc["notebook"] or "",
        "date": doc["meeting_date"], "created": fmt_time(doc["created"]), "modified": fmt_time(doc["modified"]),
        "kind": doc["category"], "tags": json.loads(doc["tags"]), "encrypted": encrypted,
        "source": doc["source"], "url": doc["url"], "thread": doc["thread"] if "thread" in doc.keys() else "",
        "people": sorted({p for s in sections for p in json.loads(s["people"])}),
        "todo": ({"done": bool(todo.get("done")), "due": fmt_time(due)[:10] if due else None,
                  "linked_note": linked_note} if doc["category"] == "todo" else None),
        "text": "" if encrypted else doc["text"],
        "sections": [] if encrypted else [
            {"section_id": s["section_id"], "heading": s["heading"] or "", "kind": s["kind"],
             "date": s["meeting_date"], "people": json.loads(s["people"]), "text": s["text"]} for s in sections],
        "attachments": [{"attachment_id": att_id, "name": a.get("name"), "type": a.get("type"),
                         "size": a.get("size") or 0, "ext": a.get("ext")}
                        for att_id, a in json.loads(doc["attachments"]).items()],
        "links": [{"url": l["url"], "label": l["label"] or ""} for l in links],
        "enrichment": [{"section_id": e["section_id"], "heading": e["heading"] or "", "enricher": e["enricher"],
                        "label": e["label"], "text": e["text"], "model": _model(e["model"], e["local"])}
                       for e in enrich],
        "transcript_links": _links_for(note_id, doc["category"], user),
    }


def notes_on(on: str, *, user: int) -> dict:
    """Every note and section from one day."""
    d = parse_date(on, "on")
    if d is None:
        raise QueryError("on is required (YYYY-MM-DD).")
    with snapshot().db() as db:
        rows = db.execute(
            "SELECT d.doc_id, d.title, d.notebook, s.section_id, s.heading, s.kind, s.people FROM sections s "
            "JOIN documents d USING (doc_id) WHERE d.user_id = ? AND s.meeting_date = ? ORDER BY d.title, s.seq",
            (user, d.isoformat())
        ).fetchall()
    notes, by_id = [], {}
    for r in rows:
        if r["doc_id"] not in by_id:
            by_id[r["doc_id"]] = {"note_id": r["doc_id"], "title": r["title"] or "", "notebook": r["notebook"] or "",
                                  "sections": []}
            notes.append(by_id[r["doc_id"]])
        by_id[r["doc_id"]]["sections"].append({"section_id": r["section_id"], "heading": r["heading"] or "",
                                               "kind": r["kind"], "people": json.loads(r["people"])})
    return {"date": d.isoformat(), "notes": notes}


def sensitive(*, user: int) -> dict:
    """What the web UI blurs: {"docs": {doc id: {category, reason, by}}, "cleared": [doc ids you said aren't]}."""
    try:
        with snapshot().db() as db:
            rows = db.execute("SELECT doc_id, state, category, reason, by FROM sensitive WHERE user_id = ?",
                              (user,)).fetchall()
    except sqlite3.OperationalError:
        return {"docs": {}, "cleared": []}  # a snapshot from before sensitivity
    return {"docs": {r["doc_id"]: {"category": r["category"], "reason": r["reason"], "by": r["by"]}
                     for r in rows if r["state"] == "sensitive"},
            "cleared": [r["doc_id"] for r in rows if r["state"] == "clear"]}


def recent(limit: int = 10, offset: int = 0, *, user: int) -> list[dict]:
    limit = max(1, min(int(limit), 50))
    with snapshot().db() as db:
        rows = db.execute("SELECT doc_id, title, notebook, modified, meeting_date, category, substr(text, 1, 200) AS "
                          "preview FROM documents WHERE user_id = ? ORDER BY modified DESC LIMIT ? OFFSET ?",
                          (user, limit, max(0, int(offset)))).fetchall()
    return [{"note_id": r["doc_id"], "title": r["title"] or "", "notebook": r["notebook"] or "",
             "kind": r["category"], "date": r["meeting_date"], "modified": fmt_time(r["modified"]),
             "preview": " ".join(r["preview"].split())} for r in rows]


def people(limit: int = 100, *, user: int) -> list[dict]:
    with snapshot().db() as db:
        rows = db.execute("SELECT name, sections FROM people WHERE user_id = ? ORDER BY sections DESC, name LIMIT ?",
                          (user, max(1, min(int(limit), 500)))).fetchall()
    return [{"name": r["name"], "sections": r["sections"]} for r in rows]


def notebooks(*, user: int) -> list[dict]:
    with snapshot().db() as db:
        rows = db.execute("SELECT n.name, count(d.doc_id) AS notes FROM notebooks n LEFT JOIN documents d "
                          "ON d.notebook_id = n.notebook_id AND d.user_id = n.user_id WHERE n.user_id = ? "
                          "GROUP BY n.notebook_id ORDER BY lower(n.name)", (user,)).fetchall()
    return [{"name": r["name"], "notes": r["notes"]} for r in rows]


def image(note_id: str, attachment_id: str, full_size: bool = False, *, user: int) -> tuple[bytes, str]:
    """(image bytes, file extension) of an image attached to a note; a reduced-size copy unless full_size."""
    with snapshot().db() as db:
        row = db.execute("SELECT attachments FROM documents WHERE doc_id = ? AND user_id = ?",
                         (note_id, user)).fetchone()
    if not row:
        raise QueryError(f"No note with id {note_id}.", 404)
    att = json.loads(row["attachments"]).get(attachment_id)
    if not att:
        raise QueryError(f"Note {note_id} has no attachment {attachment_id}.", 404)
    if att.get("type") != "image":
        raise QueryError(f"Attachment {att.get('name')} is a {att.get('type')}, not an image.")
    names = [att.get("md5")] if full_size else [att.get("thumb"), att.get("md5")]
    for name in filter(None, names):
        path = cfg.published_dir / "blobs" / name
        if path.exists():
            return path.read_bytes(), (att.get("ext") or "png").lower()
    raise QueryError("The image file is not available yet; the indexer copies images shortly after a note changes.",
                     404)


# ---------------------------------------------------------------- to-do list

def _item_key(text: str) -> str:
    """Comparable form of a checklist item: lower case, no links, punctuation or extra spaces."""
    return " ".join(re.sub(r"[^\w\s]", " ", _URL.sub(" ", text.lower())).split())


def _same_item(a: str, b: str) -> bool:
    """Two checklist texts are the same task when equal, or when one is a 20+ character start of the other (an item
    copied into a later note and then extended)."""
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    return len(short) >= 20 and long.startswith(short)


def open_items(days: int | None = None, person: str | None = None, after: str | None = None,
               before: str | None = None, notebook: str | None = None, include_carried_over: bool = False,
               limit: int = 50, *, user: int) -> dict:
    """Unchecked checklist items and open Note Station to-dos, newest first.

    An item counts as done when ticked in its note, or when the same item is ticked in a later note; an item copied
    into several notes and still open is listed once, at its newest note.
    """
    limit = max(1, min(int(limit), 200))
    start = parse_date(after, "after")
    if days is not None:
        days = int(days)
        if days < 1:
            raise QueryError("days must be 1 or more.")
        since = today() - timedelta(days=days - 1)
        start = max(start, since) if start else since
    end = parse_date(before, "before")
    where, args = ["s.user_id = ?"], [user]
    if person:
        where.append("s.people LIKE ?")
        args.append(f'%{person.strip()}%')
    if notebook:
        where.append("lower(d.notebook) = lower(?)")
        args.append(notebook.strip())
    with snapshot().db() as db:
        # every checklist item (a few hundred at most), so ticks in later notes are seen even outside the filters
        everything = db.execute(
            "SELECT c.text, c.done, s.meeting_date, s.section_id FROM checklist c JOIN sections s USING (section_id) "
            "WHERE s.user_id = ?", (user,)).fetchall()
        candidates = db.execute(
            f"SELECT c.text, s.meeting_date, s.heading, s.section_id, d.title, d.doc_id FROM checklist c "
            f"JOIN sections s USING (section_id) JOIN documents d USING (doc_id) WHERE c.done = 0 AND "
            f"{' AND '.join(where)} ORDER BY s.meeting_date DESC, s.seq, c.seq", args).fetchall()
        todo_where, todo_args = ["d.user_id = ?", "d.category = 'todo'", "json_extract(d.todo, '$.done') = 0"], [user]
        if person:
            todo_where.append("s.people LIKE ?")
            todo_args.append(f'%{person.strip()}%')
        if start:
            todo_where.append("d.meeting_date >= ?")
            todo_args.append(start.isoformat())
        if end:
            todo_where.append("d.meeting_date < ?")
            todo_args.append(end.isoformat())
        todos = db.execute(
            f"SELECT DISTINCT d.title, d.meeting_date, d.doc_id, json_extract(d.todo, '$.due_date') AS due "
            f"FROM documents d JOIN sections s USING (doc_id) WHERE {' AND '.join(todo_where)} "
            f"ORDER BY d.meeting_date DESC LIMIT ?", (*todo_args, limit)).fetchall()

    keyed = [(_item_key(r["text"]), r) for r in everything]
    items, carried, seen = [], 0, []
    for r in candidates:
        key = _item_key(r["text"])
        if not key:
            continue
        # ticked in a later note (or later the same day) under the same or an extended wording
        ticked_later = any(o["done"] and o["meeting_date"] >= r["meeting_date"] and o["section_id"] != r["section_id"]
                           and _same_item(key, k) for k, o in keyed)
        if ticked_later and not include_carried_over:
            carried += 1
            continue
        if any(_same_item(key, k) for k in seen):
            continue  # an older copy of an item already listed at its newest note
        seen.append(key)
        if start and r["meeting_date"] < start.isoformat():
            continue
        if end and r["meeting_date"] >= end.isoformat():
            continue
        copies = sum(1 for k, o in keyed if not o["done"] and _same_item(key, k)) - 1
        items.append({"text": r["text"], "date": r["meeting_date"], "note_id": r["doc_id"], "title": r["title"] or "",
                      "heading": r["heading"] or "", "section_id": r["section_id"],
                      "earlier_copies": max(copies, 0), "ticked_later": ticked_later})

    def _due(value):
        if not value:
            return None
        return fmt_time(value)[:10] if isinstance(value, (int, float)) else str(value)

    return {"since": start.isoformat() if start else None, "days": days, "total": len(items), "items": items[:limit],
            "carried_over": carried,
            "todos": [{"title": r["title"] or "", "created": r["meeting_date"], "due": _due(r["due"]),
                       "note_id": r["doc_id"]} for r in todos]}


# ---------------------------------------------------------------- transcripts linked to notes

_STEP_WORD = re.compile(r"[a-z][a-z0-9\-]{3,}")
_STEP_STOP = {"with", "from", "that", "this", "into", "about", "their", "them", "they", "send", "make", "take",
              "follow", "check", "update", "review", "share", "work", "team", "will", "should", "need", "needs"}


def _mine(owner: str | None, user: int) -> bool:
    if not owner or user != OWNER:  # OWNER_NAMES are the owner's; other people's names come with their settings
        return False
    o = " ".join(owner.lower().replace(".", " ").split())
    for n in (x.strip().lower() for x in cfg.owner_names if x.strip()):
        if o == n or o.split()[0] == n or (" " in n and (o in n or n in o)):
            return True
    return False


def _covered(step: str, text: str) -> bool:
    words = {w for w in _STEP_WORD.findall(step.lower()) if w not in _STEP_STOP}
    if not words:
        return True
    have = set(_STEP_WORD.findall(text.lower()))
    return len(words & have) / len(words) >= 0.5


def _links_for(doc_id: str, category: str, user: int) -> list[dict]:
    """For a note: its sections' transcripts. For a transcript: the note sections it belongs to. Each link lists
    the user's next steps from the transcript that the note section doesn't mention (the gap check)."""
    with snapshot().db() as db:
        try:
            if category == "transcript":
                rows = db.execute(
                    "SELECT l.*, s.heading, s.text AS stext, d.doc_id AS note_id, d.title AS note_title, "
                    "s.meeting_date FROM transcript_links l JOIN sections s USING (section_id) JOIN documents d "
                    "ON d.doc_id = s.doc_id WHERE l.transcript_id = ? AND s.user_id = ? ORDER BY l.score DESC",
                    (doc_id, user)).fetchall()
            else:
                rows = db.execute(
                    "SELECT l.*, s.heading, s.text AS stext, t.title AS transcript_title, t.meeting_date FROM "
                    "transcript_links l JOIN sections s USING (section_id) JOIN documents t ON t.doc_id = "
                    "l.transcript_id WHERE s.doc_id = ? AND t.user_id = ? ORDER BY l.score DESC", (doc_id, user)).fetchall()
            heads = {}
            out = []
            for r in rows:
                steps = db.execute("SELECT text, owner, due FROM action_items WHERE doc_id = ? ORDER BY seq",
                                   (r["transcript_id"],)).fetchall()
                checklist = " ".join(x[0] for x in db.execute("SELECT text FROM checklist WHERE section_id = ?",
                                                                (r["section_id"],)))
                note_text = f"{r['stext']} {checklist}"
                missing = [{"text": s["text"], "due": s["due"]} for s in steps
                           if _mine(s["owner"], user) and not _covered(s["text"], note_text)]
                details = json.loads(r["details"] or "{}")
                alts = []
                for a in details.get("alternatives", []):
                    if a["section_id"] not in heads:
                        h = db.execute("SELECT s.heading, d.title FROM sections s JOIN documents d USING (doc_id) "
                                       "WHERE s.section_id = ? AND d.user_id = ?", (a["section_id"], user)).fetchone()
                        heads[a["section_id"]] = (h["title"], h["heading"]) if h else None
                    if heads[a["section_id"]]:
                        alts.append({"section_id": a["section_id"], "score": a["score"],
                                     "title": heads[a["section_id"]][0], "heading": heads[a["section_id"]][1] or ""})
                link = {"transcript_id": r["transcript_id"], "section_id": r["section_id"], "status": r["status"],
                        "method": r["method"], "score": r["score"], "heading": r["heading"] or "",
                        "features": {k: v for k, v in details.items() if k != "alternatives"},
                        "alternatives": alts, "missing_steps": missing}
                if category == "transcript":
                    link.update(note_id=r["note_id"], note_title=r["note_title"], date=r["meeting_date"])
                else:
                    link.update(transcript_title=r["transcript_title"], date=r["meeting_date"])
                out.append(link)
            return out
        except Exception:
            return []  # an index from before links existed


def link_candidates(transcript_id: str, *, user: int) -> list[dict]:
    """Note sections a transcript could belong to: its own note's sections when attached, else the same day +/- 1."""
    with snapshot().db() as db:
        t = db.execute("SELECT meeting_date FROM documents WHERE doc_id = ? AND user_id = ?",
                       (transcript_id, user)).fetchone()
        if not t:
            raise QueryError("No such transcript.", 404)
        if "#att:" in transcript_id:
            rows = db.execute("SELECT s.section_id, s.heading, d.title, s.meeting_date FROM sections s JOIN documents d "
                              "USING (doc_id) WHERE s.doc_id = ? AND d.user_id = ? ORDER BY s.seq",
                              (transcript_id.split("#att:")[0], user)).fetchall()
        else:
            d = date.fromisoformat(t[0])
            rows = db.execute(
                "SELECT s.section_id, s.heading, d.title, s.meeting_date FROM sections s JOIN documents d USING "
                "(doc_id) WHERE d.user_id = ? AND d.category = 'note' AND s.meeting_date BETWEEN ? AND ? ORDER BY "
                "s.meeting_date, d.title, s.seq",
                (user, (d - timedelta(days=1)).isoformat(), (d + timedelta(days=1)).isoformat())).fetchall()
    return [{"section_id": r[0], "heading": r[1] or "", "title": r[2], "date": r[3]} for r in rows]


# ---------------------------------------------------------------- next steps from meetings

def action_items(days: int | None = 30, owner: str | None = None, note_id: str | None = None, *, user: int) -> dict:
    """Next steps extracted from meeting transcripts and summaries, newest meetings first, with their owners."""
    where, args = ["d.user_id = ?"], [user]
    if days:
        days = int(days)
        if days < 1:
            raise QueryError("days must be 1 or more.")
        where.append("d.meeting_date >= ?")
        args.append((today() - timedelta(days=days - 1)).isoformat())
    if owner:
        where.append("lower(a.owner) LIKE ?")
        args.append(f"%{owner.strip().lower()}%")
    if note_id:
        where.append("a.doc_id = ?")
        args.append(note_id)
    with snapshot().db() as db:
        try:
            rows = db.execute(
                f"SELECT a.doc_id, a.seq, a.text, a.owner, a.due, a.quote, a.section_id, d.title, d.meeting_date, "
                f"d.category, d.source, d.url FROM action_items a JOIN documents d USING (doc_id) WHERE "
                f"{' AND '.join(where)} ORDER BY d.meeting_date DESC, a.doc_id, a.seq", args).fetchall()
        except Exception:
            rows = []  # an index from before next steps existed
    return {"items": [{"note_id": r["doc_id"], "seq": r["seq"], "text": r["text"], "owner": r["owner"],
                       "due": r["due"], "quote": r["quote"], "section_id": r["section_id"], "meeting": r["title"],
                       "date": r["meeting_date"], "kind": r["category"], "source": r["source"], "url": r["url"]}
                      for r in rows]}


# ---------------------------------------------------------------- start-up

def warm_up():
    """Load the snapshot and the embedding model before the first search instead of during it."""
    import time
    for _ in range(60):
        snap = reader.current()
        if snap:
            vm = _vector_matrix(snap, OWNER)
            if vm:
                from . import embedding
                embedding.embed_query("warm up", vm[2])
                log.info("embedding model loaded")
            return
        time.sleep(5)
