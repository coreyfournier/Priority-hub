"""Documents: what Ask writes for the user, kept per person with every version, previewed and downloaded.

A document is Markdown. It is cleaned when it is saved, so nothing stored can run or load anything when it is shown or
opened elsewhere: HTML tags are removed (outside code blocks), images become plain links (an image loads by itself, and
its address could carry data out), and links keep only http(s) and mailto addresses. The page shows documents through
the same renderer as notes, which builds the page from text and never inserts HTML.

Downloads are made here from the cleaned text: Markdown, plain text, and CSV (one table of the document; a cell that
starts with = + - @ is prefixed with ' so a spreadsheet never runs it as a formula). They are sent as attachments with
nosniff and a CSP that allows nothing, so a browser never runs one as a page. PDF is the browser's Print on the
preview.

Search gets each document's summary (written by Ask from the conversation that made it) followed by the current
version's full text.
"""
from __future__ import annotations

import csv
import io
import re
import sqlite3
import time
import unicodedata
import uuid

from ..users import OWNER

MAX_BODY = 200_000
MAX_TITLE = 200
MAX_SUMMARY = 2000
MAX_VERSIONS = 50
FORMATS = ("md", "txt", "csv")

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    user_id  INTEGER NOT NULL,
    id       TEXT NOT NULL,
    title    TEXT NOT NULL,
    summary  TEXT NOT NULL DEFAULT '',   -- what it is and why, from the conversation that wrote it (searchable)
    ask_id   TEXT NOT NULL DEFAULT '',   -- the question that wrote it
    version  INTEGER NOT NULL,           -- the current version
    created  REAL NOT NULL,
    updated  REAL NOT NULL,
    PRIMARY KEY (user_id, id)
);
CREATE TABLE IF NOT EXISTS document_versions (
    user_id  INTEGER NOT NULL,
    doc_id   TEXT NOT NULL,
    version  INTEGER NOT NULL,
    body     TEXT NOT NULL,
    note     TEXT NOT NULL DEFAULT '',   -- what changed
    ask_id   TEXT NOT NULL DEFAULT '',
    created  REAL NOT NULL,
    PRIMARY KEY (user_id, doc_id, version)
);
"""

# ------------------------------------------------------------ cleaning

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f​-‏‪-‮⁦-⁩]")
_FENCE = re.compile(r"^\s*(```|~~~)")
_COMMENT = re.compile(r"<!--.*?(-->|$)", re.S)
_TAG = re.compile(r"</?[A-Za-z!?][^<>]*>")
_OPEN = re.compile(r"<(?=[A-Za-z!?/])")  # what's left that could start a tag (an unclosed one): "<b" -> "< b"
_TARGET = r"\(\s*<?((?:[^()\s<>]|\([^()\s]*\))*)>?(?:\s+\"[^\"]*\")?\s*\)"  # an address may hold (balanced) brackets
_IMAGE = re.compile(r"!\[([^\]]*)\]" + _TARGET)
_LINK = re.compile(r"(?<!!)\[([^\]]*)\]" + _TARGET)
_REF_DEF = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*(\S+).*$")
_SAFE_URL = re.compile(r"^(https?://[^\s\"'<>`]+|mailto:[^\s\"'<>`]+)$", re.I)


def _safe_url(url: str) -> bool:
    return bool(_SAFE_URL.match(url.strip()))


def clean_text(text: str, limit: int) -> str:
    """One line of plain text (a title): no tags, no control characters, no line breaks."""
    text = _CONTROL.sub("", unicodedata.normalize("NFC", str(text or "")))
    text = _OPEN.sub("< ", _TAG.sub("", _COMMENT.sub("", text)))
    return " ".join(text.split())[:limit]


def clean_markdown(md: str, limit: int = MAX_BODY) -> str:
    """Markdown that can't run or load anything: see the module's docstring."""
    md = _CONTROL.sub("", unicodedata.normalize("NFC", str(md or "")).replace("\r\n", "\n").replace("\r", "\n"))
    out, fence = [], False
    # comments can span lines: take them out first (outside code blocks they're never shown anyway)
    parts = re.split(r"(^\s*(?:```|~~~).*$)", md, flags=re.M)
    joined = []
    for p in parts:
        if _FENCE.match(p):
            fence = not fence
            joined.append(p)
        else:
            joined.append(p if fence else _COMMENT.sub("", p))
    fence = False
    for line in "".join(joined).split("\n"):
        if _FENCE.match(line):
            fence = not fence
            out.append(line)
            continue
        if fence:
            out.append(line)  # code is shown as text everywhere: kept as written
            continue
        line = re.sub(r"<((?:https?://|mailto:)[^<>\s]+)>", r"\1", line)  # an autolink stays as its bare address
        line = _OPEN.sub("< ", _TAG.sub("", line))
        line = _IMAGE.sub(lambda m: f"[{m.group(1) or 'image'}]({m.group(2)})" if _safe_url(m.group(2))
                          else (m.group(1) or ""), line)
        line = _LINK.sub(lambda m: f"[{m.group(1)}]({m.group(2)})" if _safe_url(m.group(2)) else m.group(1), line)
        ref = _REF_DEF.match(line)
        if ref and not _safe_url(ref.group(1)):
            continue
        out.append(line)
    if fence:
        out.append("```")  # an unclosed code block is closed, so nothing after it changes meaning
    return "\n".join(out).strip()[:limit]


# ------------------------------------------------------------ exports

def _cells(line: str) -> list[str]:
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def tables(md: str) -> list[list[list[str]]]:
    """The pipe tables of a document, each as rows of cells (header first, the --- line left out)."""
    found, cur, fence = [], None, False
    for line in md.split("\n"):
        if _FENCE.match(line):
            fence = not fence
        if not fence and line.strip().startswith("|"):
            row = _cells(line)
            if all(re.fullmatch(r":?-{2,}:?", c) for c in row if c) and any(row):
                continue
            if cur is None:
                cur = []
                found.append(cur)
            cur.append(row)
        else:
            cur = None
    return [t for t in found if t]


def _plain_inline(text: str) -> str:
    text = _LINK.sub(lambda m: f"{m.group(1)} ({m.group(2)})" if m.group(2) else m.group(1), text)
    text = re.sub(r"(\*\*|__)(.+?)\1", r"\2", text)
    text = re.sub(r"(?<![\w*])[*_]([^*_\s][^*_]*)[*_](?![\w*])", r"\1", text)
    return re.sub(r"`([^`]+)`", r"\1", text)


def to_text(md: str) -> str:
    """Plain text: headings, lists and tables kept readable, the Markdown marks taken off."""
    out, fence = [], False
    lines = md.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if _FENCE.match(line):
            fence = not fence
            i += 1
            continue
        if fence:
            out.append("    " + line)
            i += 1
            continue
        if line.strip().startswith("|"):
            block = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                row = _cells(lines[i])
                if not all(re.fullmatch(r":?-{2,}:?", c) for c in row if c):
                    block.append([_plain_inline(c) for c in row])
                i += 1
            widths = [max(len(r[c]) if c < len(r) else 0 for r in block) for c in range(max(map(len, block)))]
            for n, r in enumerate(block):
                out.append("  ".join((r[c] if c < len(r) else "").ljust(widths[c]) for c in range(len(widths))).rstrip())
                if n == 0 and len(block) > 1:
                    out.append("  ".join("-" * w for w in widths))
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            title = _plain_inline(m.group(2)).strip()
            out += ["", title, ("=" if len(m.group(1)) == 1 else "-") * len(title)] if len(m.group(1)) <= 2 else ["", title]
        else:
            line = re.sub(r"^(\s*)[-*+]\s+\[( |x|X)\]\s+", lambda m: f"{m.group(1)}[{'x' if m.group(2).strip() else ' '}] ", line)
            line = re.sub(r"^(\s*)[*+]\s+", r"\1- ", line)
            line = re.sub(r"^>\s?", "  ", line)
            out.append(_plain_inline(line))
        i += 1
    return "\n".join(out).strip() + "\n"


def _cell(v: str) -> str:
    v = _plain_inline(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def to_csv(table: list[list[str]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    for row in table:
        w.writerow([_cell(c) for c in row])
    return "﻿" + buf.getvalue()  # the byte-order mark makes Excel read it as UTF-8


def filename(title: str, ext: str) -> str:
    base = re.sub(r"[^\w\- ]+", "", unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode())
    base = re.sub(r"\s+", "-", base.strip()).strip("-")[:80] or "document"
    return f"{base}.{ext}"


# ------------------------------------------------------------ the store

class Documents:
    def __init__(self, db, user: int = OWNER, now=time.time):
        self.db, self.user, self.now = db, user, now
        self.on_change = lambda: None  # set by the hub: the person's open pages hear about it
        with db.lock:
            db.conn.executescript(SCHEMA)
            db.conn.commit()

    def _row(self, doc_id: str) -> dict:
        r = self.db.conn.execute("SELECT * FROM documents WHERE user_id = ? AND id = ?", (self.user, doc_id)).fetchone()
        if not r:
            raise ValueError(f"no such document: {doc_id}")
        return dict(r)

    def _changed(self):
        self.db._changed()  # the summary is in the search snapshot
        try:
            self.on_change()
        except Exception:
            pass

    def _save_version(self, doc_id: str, version: int, body: str, note: str, ask_id: str, t: float):
        self.db.conn.execute("INSERT INTO document_versions VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (self.user, doc_id, version, body, clean_text(note, 300), ask_id, t))
        self.db.conn.execute("DELETE FROM document_versions WHERE user_id = ? AND doc_id = ? AND version <= ?",
                             (self.user, doc_id, version - MAX_VERSIONS))

    def create(self, title: str, body: str, summary: str = "", ask_id: str = "") -> dict:
        title = clean_text(title, MAX_TITLE) or "Untitled document"
        body = clean_markdown(body)
        if not body:
            raise ValueError("the document is empty")
        doc_id, t = uuid.uuid4().hex[:12], self.now()
        with self.db.lock:
            self.db.conn.execute("INSERT INTO documents VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                                 (self.user, doc_id, title, clean_text(summary, MAX_SUMMARY), ask_id, t, t))
            self._save_version(doc_id, 1, body, "written", ask_id, t)
            self.db.conn.commit()
        self._changed()
        return self.get(doc_id)

    def revise(self, doc_id: str, body: str | None = None, edits: list | None = None, append: str = "",
               summary: str = "", note: str = "", ask_id: str = "") -> dict:
        """A new version: the whole text, find-and-replace edits (each find must occur exactly once) or text to add."""
        with self.db.lock:
            d = self._row(doc_id)
            current = self._body(doc_id, d["version"])
            if body is not None and str(body).strip():
                new = str(body)
            else:
                new = current
                for e in edits or []:
                    if not isinstance(e, dict):
                        raise ValueError("each edit is {find, replace}")
                    find, repl = str(e.get("find") or ""), str(e.get("replace") or "")
                    n = new.count(find) if find else 0
                    if n != 1:
                        raise ValueError(f"the text to find must occur exactly once (found {n} times): {find[:80]!r}")
                    new = new.replace(find, repl)
                if append:
                    new = new.rstrip() + "\n\n" + str(append)
            new = clean_markdown(new)
            if not new:
                raise ValueError("the document would be empty")
            if new == current and not summary:
                return self.get(doc_id)
            t, v = self.now(), d["version"] + 1
            if new != current:
                self._save_version(doc_id, v, new, note or "revised", ask_id, t)
            else:
                v = d["version"]
            self.db.conn.execute("UPDATE documents SET version = ?, updated = ?, summary = ? WHERE user_id = ? AND id = ?",
                                 (v, t, clean_text(summary, MAX_SUMMARY) if summary else d["summary"], self.user, doc_id))
            self.db.conn.commit()
        self._changed()
        return self.get(doc_id)

    def _body(self, doc_id: str, version: int) -> str:
        r = self.db.conn.execute("SELECT body FROM document_versions WHERE user_id = ? AND doc_id = ? AND version = ?",
                                 (self.user, doc_id, version)).fetchone()
        if not r:
            raise ValueError(f"no such version: {version}")
        return r["body"]

    def get(self, doc_id: str, version: int | None = None) -> dict:
        with self.db.lock:
            d = self._row(doc_id)
            v = d["version"] if version is None else int(version)
            body = self._body(doc_id, v)
            versions = [dict(r) for r in self.db.conn.execute(
                "SELECT version, note, ask_id, created FROM document_versions WHERE user_id = ? AND doc_id = ? "
                "ORDER BY version DESC", (self.user, doc_id))]
        return {**{k: d[k] for k in ("id", "title", "summary", "ask_id", "version", "created", "updated")},
                "shown_version": v, "body": body, "tables": len(tables(body)), "versions": versions}

    def list(self, q: str = "", limit: int = 50, offset: int = 0) -> dict:
        where, args = "WHERE d.user_id = ?", [self.user]
        for word in q.split()[:8]:
            like = f"%{word.replace('%', '').replace('_', '')}%"
            where += " AND (d.title LIKE ? OR d.summary LIKE ?)"
            args += [like, like]
        with self.db.lock:
            total = self.db.conn.execute(f"SELECT count(*) FROM documents d {where}", args).fetchone()[0]
            rows = self.db.conn.execute(
                f"SELECT d.id, d.title, d.summary, d.ask_id, d.version, d.created, d.updated, length(v.body) AS size "
                f"FROM documents d JOIN document_versions v ON v.user_id = d.user_id AND v.doc_id = d.id "
                f"AND v.version = d.version {where} ORDER BY d.updated DESC, d.created DESC, d.rowid DESC LIMIT ? OFFSET ?",
                [*args, max(1, min(limit, 200)), max(0, offset)]).fetchall()
        return {"documents": [dict(r) for r in rows], "total": total}

    def rename(self, doc_id: str, title: str) -> dict:
        title = clean_text(title, MAX_TITLE)
        if not title:
            raise ValueError("a title is needed")
        with self.db.lock:
            self._row(doc_id)
            self.db.conn.execute("UPDATE documents SET title = ?, updated = ? WHERE user_id = ? AND id = ?",
                                 (title, self.now(), self.user, doc_id))
            self.db.conn.commit()
        self._changed()
        return self.get(doc_id)

    def restore(self, doc_id: str, version: int) -> dict:
        """Bring back an earlier version, as a new version (nothing is lost)."""
        with self.db.lock:
            self._row(doc_id)
            old = self._body(doc_id, int(version))
        return self.revise(doc_id, body=old, note=f"restored version {int(version)}")

    def delete(self, doc_id: str) -> None:
        with self.db.lock:
            self._row(doc_id)
            self.db.conn.execute("DELETE FROM document_versions WHERE user_id = ? AND doc_id = ?", (self.user, doc_id))
            self.db.conn.execute("DELETE FROM documents WHERE user_id = ? AND id = ?", (self.user, doc_id))
            self.db.conn.commit()
        self._changed()

    def export(self, doc_id: str, fmt: str, table: int = 1, version: int | None = None) -> tuple[bytes, str, str]:
        """(content, file name, content type) of a download."""
        if fmt not in FORMATS:
            raise ValueError(f"download as one of: {', '.join(FORMATS)}")
        d = self.get(doc_id, version)
        body, title = d["body"], d["title"]
        if fmt == "md":
            return (f"# {title}\n\n{body}\n" if not body.lstrip().startswith("# ") else body + "\n").encode(), \
                filename(title, "md"), "text/markdown; charset=utf-8"
        if fmt == "txt":
            return to_text(body if body.lstrip().startswith("# ") else f"# {title}\n\n{body}").encode(), \
                filename(title, "txt"), "text/plain; charset=utf-8"
        found = tables(body)
        if not found:
            raise ValueError("this document has no table to download as CSV")
        if not 1 <= table <= len(found):
            raise ValueError(f"the document has {len(found)} table(s)")
        name = filename(title + (f" table {table}" if len(found) > 1 else ""), "csv")
        return to_csv(found[table - 1]).encode(), name, "text/csv; charset=utf-8"


def for_snapshot(db, user: int) -> list[dict]:
    """Each of the person's documents for search: title, and as text the summary (what it is and why) followed by
    the current version's full text, so both what it's about and what it says are found."""
    with db.lock:
        try:
            rows = [dict(r) for r in db.conn.execute(
                "SELECT d.id, d.title, d.summary, d.created, d.updated, coalesce(v.body, '') AS body "
                "FROM documents d LEFT JOIN document_versions v "
                "ON v.user_id = d.user_id AND v.doc_id = d.id AND v.version = d.version WHERE d.user_id = ?", (user,))]
        except sqlite3.OperationalError:  # no documents table yet
            return []
    for r in rows:
        r["text"] = "\n\n".join(t for t in (r["summary"].strip(), r.pop("body").strip()) if t) or r["title"]
    return rows
