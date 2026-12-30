"""The notes search index: one entry per section, for word, phrase and close-spelling search, with filters.

Two interfaces: NotesIndexWriter (the indexer keeps it in step with notes.db and publishes a copy with each snapshot)
and NotesSearchReader (the search server ranks sections in a published copy, fusing the word and phrase rankings with
a ranking by meaning that core.py works out from the embeddings). Today both are Tantivy.

Tantivy readers create lock files, so they cannot open an index on a read-only mount: a published copy is opened from
the reader's private local copy (searchindex.SnapshotReader).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from html import unescape
from pathlib import Path
from typing import Protocol

import tantivy

INDEX_VERSION = "4"  # 4: fields for facet counts; 3: user_id on every section
TEXT_FIELDS = ["title", "heading", "body", "people", "notebook", "tags", "enrichment"]
FIELD_BOOSTS = {"title": 2.0, "heading": 2.0, "people": 2.0, "tags": 1.5, "notebook": 0.5, "enrichment": 0.7}
RRF_K = 60  # reciprocal rank fusion: how much a top rank counts over a lower one
OPERATORS = re.compile(r'["()*:^~]|\b(AND|OR|NOT)\b')  # the query syntax: a query with these is taken as written


@dataclass
class SearchFilters:
    user: int                          # only this person's sections, always
    person: str | None = None
    start: date | None = None          # on or after
    end: date | None = None            # before
    notebook: str | None = None
    kind: str | None = None
    doc_ids: list[str] | None = None   # only these documents (e.g. the days of one chat); None: any


class NotesIndexWriter(Protocol):
    def update(self, notes, doc_ids: set[str], removed: set[str]) -> None: ...  # notes: repos/notes.py
    def rebuild(self, notes) -> None: ...
    def collect_garbage(self) -> None: ...
    def copy_to(self, dest: Path) -> None: ...


# facet: (index field, how many values, the filter it narrows, as SearchFilters fields)
FACETS = {"kind": ("kind", 20, ("kind",)), "notebook": ("notebook_name", 20, ("notebook",)),
          "person": ("person", 20, ("person",)), "month": ("month", 36, ("start", "end"))}


class NotesSearchReader(Protocol):
    def facets(self, text: str, filters: SearchFilters) -> dict[str, list[tuple[str, int]]]: ...
    # sections matching the words, counted per value of each facet (kind, notebook, person, month YYYY-MM), most
    # first (months newest first); each facet ignores its own filter, so another value can be picked
    def search(self, text: str, filters: SearchFilters, by_meaning: list[str], offset: int, limit: int) -> dict: ...
    # {"total": exact matches, "more": bool, "hits": [{doc_id, section_id, title, heading, date, notebook, kind,
    #  people (list), snippet, snippet_source, match ("", "related meaning" or "close spelling"), more_parts}]}
    # text: words (already stripped of common words); empty: newest first. by_meaning: section ids, closest first.


def _schema() -> tantivy.Schema:
    sb = tantivy.SchemaBuilder()
    sb.add_text_field("section_id", stored=True, tokenizer_name="raw")
    sb.add_unsigned_field("user_id", stored=True, indexed=True, fast=True)  # whose: every search filters on it
    sb.add_text_field("doc_id", stored=True, tokenizer_name="raw")
    sb.add_text_field("kind", stored=True, tokenizer_name="raw", fast=True)
    sb.add_text_field("title", stored=True, tokenizer_name="en_stem")
    sb.add_text_field("heading", stored=True, tokenizer_name="en_stem")
    sb.add_text_field("body", stored=True, tokenizer_name="en_stem")
    sb.add_text_field("people", stored=True)
    sb.add_text_field("notebook", stored=True)
    sb.add_text_field("tags", stored=True)
    sb.add_text_field("enrichment", stored=True, tokenizer_name="en_stem")
    sb.add_date_field("date", stored=True, indexed=True, fast=True)
    sb.add_date_field("modified", stored=True, indexed=True, fast=True)
    # for facet counts (fast fields: one value each, or one per person)
    sb.add_text_field("notebook_name", stored=False, tokenizer_name="raw", fast=True)
    sb.add_text_field("person", stored=False, tokenizer_name="raw", fast=True)
    sb.add_text_field("month", stored=False, tokenizer_name="raw", fast=True)
    return sb.build()


SCHEMA = _schema()


def day(d: str | date) -> datetime:
    """A YYYY-MM-DD date as midnight UTC, which is how dates are stored in the index."""
    if isinstance(d, str):
        d = date.fromisoformat(d)
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def _section_document(doc: dict, section: dict, people: list[str], enrichment: str = "") -> tantivy.Document:
    d = tantivy.Document(
        section_id=section["section_id"], doc_id=doc["doc_id"], kind=section["kind"],
        title=doc["title"] or "", heading=section["heading"] or "", body=section["text"] or "",
        people=" | ".join(people), notebook=doc["notebook"] or "", tags=" | ".join(json.loads(doc["tags"])),
        enrichment=enrichment, date=day(section["meeting_date"]),
        modified=datetime.fromtimestamp(doc["modified"] or 0, timezone.utc),
        notebook_name=doc["notebook"] or "", month=(section["meeting_date"] or "")[:7])
    d.add_unsigned("user_id", int(doc["user_id"]))
    for p in people:
        d.add_text("person", p)
    return d


class TantivyNotesIndex:
    """The indexer's private working index."""

    def __init__(self, path: Path):
        self.path = path
        path.mkdir(parents=True, exist_ok=True)
        self.index = tantivy.Index(SCHEMA, path=str(path), reuse=True)

    def update(self, notes, doc_ids: set[str], removed: set[str]) -> None:
        """Re-index every section of the given documents and drop removed ones."""
        writer = self.index.writer(heap_size=50_000_000, num_threads=1)
        for doc_id in doc_ids | removed:
            writer.delete_documents_by_term("doc_id", doc_id)
        for doc_id in doc_ids:
            doc = notes.document(doc_id)
            if doc is None:
                continue
            for s in notes.sections(doc_id):
                enrichment = notes.enrichment_text(s["section_id"])
                writer.add_document(_section_document(doc, s, json.loads(s["people"]), enrichment))
        writer.commit()
        writer.wait_merging_threads()

    def rebuild(self, notes) -> None:
        writer = self.index.writer(heap_size=50_000_000, num_threads=1)
        writer.delete_all_documents()
        writer.commit()
        writer.wait_merging_threads()
        self.update(notes, notes.doc_ids(), set())

    def collect_garbage(self) -> None:
        writer = self.index.writer(heap_size=15_000_000, num_threads=1)
        writer.garbage_collect_files()
        writer.wait_merging_threads()

    def copy_to(self, dest: Path) -> None:
        import shutil
        shutil.copytree(self.path, dest, ignore=shutil.ignore_patterns(".tantivy-*.lock"))


def _quote(text: str) -> str:
    return '"' + text.replace("\\", " ").replace('"', " ").strip() + '"'


def _people_list(value: str) -> list[str]:
    return [p.strip() for p in value.split(" | ") if p.strip()] if value else []


class TantivyNotesSearch:
    """A published copy (opened from a private local copy)."""

    def __init__(self, path: Path):
        self.index = tantivy.Index.open(str(path))
        self.index.reload()

    # ---- queries

    def _text_query(self, query: str, fuzzy: bool):
        kwargs = {"field_boosts": FIELD_BOOSTS}
        if fuzzy:
            kwargs["fuzzy_fields"] = {f: (False, 1, True) for f in TEXT_FIELDS}
        try:
            return self.index.parse_query(query, TEXT_FIELDS, **kwargs)
        except ValueError:
            q, _errors = self.index.parse_query_lenient(query, TEXT_FIELDS, **kwargs)
            return q

    def _phrase_query(self, query: str):
        """Sections where neighbouring query words appear side by side ("operating model"), or None.

        Words are otherwise matched one by one, so a common word ("model") in a short heading can outscore the exact
        phrase in a long text, e.g. text read from a screenshot. Phrase matches therefore get a ranking of their own.
        """
        words = re.findall(r"\w+", query)
        if len(words) < 2 or OPERATORS.search(query):
            return None
        pairs = " ".join(f'"{a} {b}"' for a, b in zip(words, words[1:]))
        try:
            return self.index.parse_query(pairs, TEXT_FIELDS, field_boosts=FIELD_BOOSTS)
        except ValueError:
            return None

    def _filters(self, f: SearchFilters) -> list:
        Q = tantivy.Query
        out = [Q.term_query(SCHEMA, "user_id", f.user)]
        if f.person:
            out.append(self.index.parse_query(_quote(f.person), ["people"]))
        if f.start or f.end:
            out.append(Q.range_query(
                SCHEMA, "date", tantivy.FieldType.Date,
                day(f.start) if f.start else datetime(1970, 1, 1, tzinfo=timezone.utc),
                day(f.end) if f.end else datetime(2200, 1, 1, tzinfo=timezone.utc),  # tantivy dates end in 2262
                include_lower=True, include_upper=False))
        if f.notebook:
            out.append(self.index.parse_query(_quote(f.notebook), ["notebook"]))
        if f.kind:
            out.append(Q.term_query(SCHEMA, "kind", f.kind))
        if f.doc_ids is not None:
            out.append(Q.term_set_query(SCHEMA, "doc_id", f.doc_ids or ["(none)"]))
        return out

    @staticmethod
    def _combine(parts):
        parts = [p for p in parts if p is not None]
        if not parts:
            return tantivy.Query.all_query()
        if len(parts) == 1:
            return parts[0]
        return tantivy.Query.boolean_query([(tantivy.Occur.Must, p) for p in parts])

    # ---- snippets

    @staticmethod
    def _snippet_from(searcher, query, doc, field: str) -> str:
        try:
            gen = tantivy.SnippetGenerator.create(searcher, query, SCHEMA, field)
            gen.set_max_num_chars(240)
            return gen.snippet_from_doc(doc).to_html()
        except Exception:
            return ""

    def _snippet(self, searcher, query, doc) -> tuple[str, str]:
        """(extract with matched words in **double asterisks**, where it came from: "note" or "enrichment").

        When the words matched only in enrichment (text read from a screenshot, a linked page, a summary), the extract
        comes from there, so the reader sees why the section matched.
        """
        html, source = self._snippet_from(searcher, query, doc, "body"), "note"
        if "<b>" not in html:
            extra = self._snippet_from(searcher, query, doc, "enrichment")
            if "<b>" in extra:
                html, source = extra, "enrichment"
        if not html:
            html = (doc["body"][0] if doc["body"] else "")[:240]
        html = re.sub(r"</?b>", "**", html)
        return " ".join(unescape(html).split()), source

    # ---- facets

    def facets(self, text: str, filters: SearchFilters) -> dict[str, list[tuple[str, int]]]:
        searcher = self.index.searcher()
        words = self._text_query(text, fuzzy=False) if text else None
        out = {}
        for name, (field, size, own) in FACETS.items():
            others = replace(filters, **{f: None for f in own})
            q = self._combine([words, *self._filters(others)])
            try:
                res = searcher.aggregate(q, {"x": {"terms": {"field": field, "size": size}}})
                out[name] = [(b["key"], b["doc_count"]) for b in res["x"]["buckets"] if b["key"]]
            except Exception:
                out[name] = []  # an index from before facets
        out["month"].sort(reverse=True)
        return out

    # ---- ranking

    def search(self, text: str, filters: SearchFilters, by_meaning: list[str], offset: int, limit: int) -> dict:
        searcher = self.index.searcher()
        fs = self._filters(filters)
        needed = offset + limit + 1  # one extra tells us whether there is a next page

        def collect(want):
            if not text:
                result = searcher.search(self._combine(fs), want, count=True, order_by_field="date",
                                         order=tantivy.Order.Desc)
                candidates = [(addr, "") for _score, addr in result.hits]
                return candidates, result.count, self._combine(fs), len(result.hits) < want
            exact_q = self._combine([self._text_query(text, fuzzy=False), *fs])
            result = searcher.search(exact_q, want, count=True)
            exact = [(searcher.doc(addr)["section_id"][0], addr) for _score, addr in result.hits]
            # sections with query words side by side, ranked on their own (a subset of the word matches)
            phrase = []
            phrase_q = self._phrase_query(text)
            if phrase_q is not None:
                phrase = [(searcher.doc(a)["section_id"][0], a)
                          for _s, a in searcher.search(self._combine([phrase_q, *fs]), want).hits]
            # meaning-based matches, restricted to the same filters
            meaning = []
            close = by_meaning[:want]
            if close:
                allowed_q = self._combine([tantivy.Query.term_set_query(SCHEMA, "section_id", close), *fs])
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
            fuzzy_q = self._combine([self._text_query(text, fuzzy=True), *fs])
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
        out = []
        for doc, match, more in hits[offset:offset + limit]:
            g = lambda f: doc[f][0] if doc[f] else ""
            snippet, source = self._snippet(searcher, q, doc)
            out.append({"doc_id": g("doc_id"), "section_id": g("section_id"), "title": g("title"),
                        "heading": g("heading"), "date": f"{g('date'):%Y-%m-%d}", "notebook": g("notebook"),
                        "kind": g("kind"), "people": _people_list(g("people")), "snippet": snippet,
                        "snippet_source": source, "match": match, "more_parts": more})
        return {"total": total, "hits": out, "more": len(hits) > offset + limit}
