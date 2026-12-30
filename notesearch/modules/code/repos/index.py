"""The code search index: repositories' files, searchable by any 3+ character piece of text (identifiers included).

Two interfaces: CodeIndexWriter (the hub keeps it in step with code.db as collectors send files, and publishes a copy
with each code snapshot) and CodeIndexReader (the search server finds candidate files in a published copy). Today both
are Tantivy: path and content are cut into lowercase trigrams, so a term matches files holding all of its trigrams,
ranked by BM25 with the path weighted above the content. Trigrams anywhere in a file can come from different places,
so a candidate is only a candidate: the caller confirms the term really is in the file (modules/code/search.py).
"""
from __future__ import annotations

import shutil
import threading
from pathlib import Path
from typing import Protocol

import tantivy

INDEX_VERSION = "2"   # changes when the index layout changes: the hub rebuilds it from code.db (2: by organization)
PATH_BOOST = 8.0      # a match in the path counts this much more than one in the content
GRAM = 3


class CodeIndexWriter(Protocol):
    def put(self, files: list[dict]) -> None: ...  # id, org, repo, path, language, content: added or replaced
    def delete(self, ids: list[int]) -> None: ...
    def delete_repo(self, org: int, repo: str) -> None: ...
    def count(self) -> int: ...
    def version(self) -> str: ...  # INDEX_VERSION it was built with ('' if never)
    def reset(self) -> None: ...  # empty it, to rebuild
    def mark_built(self) -> None: ...
    def copy_to(self, dest: Path) -> None: ...  # a consistent copy, for a snapshot


class CodeIndexReader(Protocol):
    def candidates(self, refs: list[str], terms: list[str], language: str | None,
                   limit: int, offset: int = 0) -> list[tuple[int, float]]: ...  # (file id, score), best first
    # refs: the repositories to search, each "<org>:<repository key>"


def grams(term: str) -> list[str]:
    t = term.lower()
    return list(dict.fromkeys(t[i:i + GRAM] for i in range(len(t) - GRAM + 1)))


def _schema() -> tantivy.Schema:
    sb = tantivy.SchemaBuilder()
    sb.add_unsigned_field("id", stored=True, indexed=True, fast=True)
    sb.add_unsigned_field("user", stored=False, indexed=True, fast=True)  # the owner: an organization (since 2)
    sb.add_text_field("repo", stored=False, tokenizer_name="raw")
    sb.add_text_field("owner_repo", stored=False, tokenizer_name="raw")  # "<org>:<repo>": a repository's ref
    sb.add_text_field("language", stored=False, tokenizer_name="raw")
    sb.add_text_field("path", stored=False, tokenizer_name="code_trigram", index_option="freq")
    sb.add_text_field("content", stored=False, tokenizer_name="code_trigram", index_option="freq")
    return sb.build()


SCHEMA = _schema()


def _open(path: Path) -> tantivy.Index:
    path.mkdir(parents=True, exist_ok=True)
    index = tantivy.Index(SCHEMA, path=str(path), reuse=True)
    index.register_tokenizer("code_trigram", tantivy.TextAnalyzerBuilder(tantivy.Tokenizer.ngram(GRAM, GRAM, False))
                             .filter(tantivy.Filter.lowercase()).build())
    return index


class TantivyCodeIndex:
    """The hub's working copy (in its data folder)."""

    def __init__(self, path: Path):
        self.path = path
        self.index = _open(path)
        self.lock = threading.RLock()

    def _write(self, fn) -> None:
        with self.lock:
            writer = self.index.writer(heap_size=50_000_000, num_threads=1)
            fn(writer)
            writer.commit()
            writer.wait_merging_threads()
            self.index.reload()

    def put(self, files: list[dict]) -> None:
        if not files:
            return

        def write(w):
            for f in files:
                w.delete_documents_by_term("id", int(f["id"]))
                doc = tantivy.Document(repo=f["repo"], owner_repo=f"{f['org']}:{f['repo']}",
                                       language=(f.get("language") or "").lower(), path=f["path"],
                                       content=f["content"])
                doc.add_unsigned("id", int(f["id"]))
                doc.add_unsigned("user", int(f["org"]))
                w.add_document(doc)
        self._write(write)

    def delete(self, ids: list[int]) -> None:
        if ids:
            self._write(lambda w: [w.delete_documents_by_term("id", int(i)) for i in ids])

    def delete_repo(self, org: int, repo: str) -> None:
        self._write(lambda w: w.delete_documents_by_term("owner_repo", f"{org}:{repo}"))

    def count(self) -> int:
        with self.lock:
            return self.index.searcher().num_docs

    def version(self) -> str:
        marker = self.path / "BUILT"
        return marker.read_text().strip() if marker.exists() else ""

    def reset(self) -> None:
        with self.lock:
            (self.path / "BUILT").unlink(missing_ok=True)
            self._write(lambda w: w.delete_all_documents())

    def mark_built(self) -> None:
        (self.path / "BUILT").write_text(INDEX_VERSION)

    def copy_to(self, dest: Path) -> None:
        with self.lock:  # no writes while it is copied: the copy is one consistent commit
            shutil.copytree(self.path, dest, ignore=shutil.ignore_patterns(".tantivy-*.lock", "BUILT"))


class TantivyCodeSearch:
    """A published copy, opened from a private local copy (Tantivy can't open an index on a read-only mount)."""

    def __init__(self, path: Path):
        self.index = _open(path)
        self.index.reload()

    def candidates(self, refs: list[str], terms: list[str], language: str | None,
                   limit: int, offset: int = 0) -> list[tuple[int, float]]:
        Q, must = tantivy.Query, tantivy.Occur.Must
        parts = [Q.term_set_query(SCHEMA, "owner_repo", refs)]
        if language:
            parts.append(Q.term_query(SCHEMA, "language", language.strip().lower()))
        for term in terms:
            g = grams(term)
            in_field = lambda field: Q.boolean_query([(must, Q.term_query(SCHEMA, field, x)) for x in g])
            # every trigram of the term, in the path or in the content
            parts.append(Q.boolean_query([(tantivy.Occur.Should, Q.boost_query(in_field("path"), PATH_BOOST)),
                                          (tantivy.Occur.Should, in_field("content"))]))
        searcher = self.index.searcher()
        hits = searcher.search(Q.boolean_query([(must, p) for p in parts]), limit, offset=offset).hits
        return [(searcher.doc(addr)["id"][0], score) for score, addr in hits]
