"""Documents: what Ask writes for the user, kept per person with every version, previewed and downloaded.

A document is Markdown. It is cleaned when it is saved, so nothing stored can run or load anything when it is shown or
opened elsewhere: HTML tags are removed (outside code blocks), images from elsewhere become plain links (an image
loads by itself, and its address could carry data out; the document's own files are shown, see Files below), and
links keep only http(s), mailto and the document's own files. The page shows documents through the same renderer as
notes, which builds the page from text and never inserts HTML.

Downloads are made here from the cleaned text: Markdown, plain text, and CSV (one table of the document; a cell that
starts with = + - @ is prefixed with ' so a spreadsheet never runs it as a formula). They are sent as attachments with
nosniff and a CSP that allows nothing, so a browser never runs one as a page. PDF is the browser's Print on the
preview.

Files: a document can carry files (an image or spreadsheet Ask's run_code made). Its text refers to them as
files/<name>: an image ![alt](files/qr.png) is shown, a link [the sheet](files/data.xlsx) downloads. Those addresses are
on the hub itself, so showing one sends nothing anywhere. Only PNG, JPEG, GIF and WebP are shown in the page; every other
file is only offered as a download (never shown or run as a page).

Search gets each document's summary (written by Ask from the conversation that made it) followed by the current
version's full text.
"""
from __future__ import annotations

import csv
import io
import re
import threading
import time
import unicodedata
import uuid

from ..users import OWNER

MAX_BODY = 200_000
MAX_TITLE = 200
MAX_SUMMARY = 2000
MAX_VERSIONS = 50
FORMATS = ("md", "txt", "csv")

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
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-]{0,99}")
_FILE_REF = re.compile(r"^files/([A-Za-z0-9][A-Za-z0-9._\-]{0,99})$")
SHOWN_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
MAX_FILE = 10 * 1024 * 1024
MAX_FILES = 20
TEXT_TYPES = {"application/json", "application/javascript", "application/xml", "image/svg+xml", "application/x-sh"}


def is_text(mime: str, data: bytes) -> bool:
    """A file Ask can read and change as text (HTML, code, CSV, JSON, ...), not a picture or other binary."""
    if not (str(mime).startswith("text/") or mime in TEXT_TYPES or mime == "application/octet-stream"):
        return False
    try:
        return "\x00" not in data.decode("utf-8")
    except UnicodeDecodeError:
        return False


TEXT_MIMES = {"html": "text/html", "htm": "text/html", "css": "text/css", "js": "application/javascript",
              "json": "application/json", "csv": "text/csv", "md": "text/markdown", "txt": "text/plain",
              "py": "text/x-python", "svg": "image/svg+xml", "xml": "application/xml", "sh": "application/x-sh",
              "yaml": "text/yaml", "yml": "text/yaml", "ts": "text/plain", "sql": "text/plain"}


def text_mime(name: str) -> str:
    """The type a text file Ask attaches is stored as, from its extension (plain text when unknown)."""
    return TEXT_MIMES.get(name.rsplit(".", 1)[-1].lower() if "." in name else "", "text/plain")


def apply_edits(text: str, edits: list | None) -> str:
    """Find-and-replace edits, each {find, replace}; each find must occur exactly once."""
    for e in edits or []:
        if not isinstance(e, dict):
            raise ValueError("each edit is {find, replace}")
        find, repl = str(e.get("find") or ""), str(e.get("replace") or "")
        n = text.count(find) if find else 0
        if n != 1:
            raise ValueError(f"the text to find must occur exactly once (found {n} times): {find[:80]!r}")
        text = text.replace(find, repl)
    return text


def _safe_url(url: str) -> bool:
    return bool(_SAFE_URL.match(url.strip()))


def _own_file(url: str) -> bool:
    """files/<name>: one of the document's own files (served by the hub)."""
    return bool(_FILE_REF.match(url.strip()))


def file_refs(md: str) -> set[str]:
    """The names of the files a document's text refers to (files/<name>)."""
    return set(re.findall(r"\]\(\s*<?files/([A-Za-z0-9][A-Za-z0-9._\-]{0,99})>?\s*\)", md or ""))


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
        line = _IMAGE.sub(lambda m: f"![{m.group(1)}]({m.group(2)})" if _own_file(m.group(2))
                          else f"[{m.group(1) or 'image'}]({m.group(2)})" if _safe_url(m.group(2))
                          else (m.group(1) or ""), line)
        line = _LINK.sub(lambda m: f"[{m.group(1)}]({m.group(2)})" if _safe_url(m.group(2)) or _own_file(m.group(2))
                         else m.group(1), line)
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
        self.docs = db.repo("documents")
        self.lock = threading.RLock()  # a revision reads the current version, then writes the next one

    def _row(self, doc_id: str) -> dict:
        r = self.docs.get(self.user, doc_id)
        if not r:
            raise ValueError(f"no such document: {doc_id}")
        return r

    def _changed(self):
        self.db._changed()  # the summary is in the search snapshot
        try:
            self.on_change()
        except Exception:
            pass

    def create(self, title: str, body: str, summary: str = "", ask_id: str = "") -> dict:
        title = clean_text(title, MAX_TITLE) or "Untitled document"
        body = clean_markdown(body)
        if not body:
            raise ValueError("the document is empty")
        doc_id, t = uuid.uuid4().hex[:12], self.now()
        self.docs.add(self.user, {"id": doc_id, "title": title, "summary": clean_text(summary, MAX_SUMMARY),
                                  "ask_id": ask_id, "created": t}, body, "written", MAX_VERSIONS)
        self._changed()
        return self.get(doc_id)

    def revise(self, doc_id: str, body: str | None = None, edits: list | None = None, append: str = "",
               summary: str = "", note: str = "", ask_id: str = "") -> dict:
        """A new version: the whole text, find-and-replace edits (each find must occur exactly once) or text to add."""
        with self.lock:
            d = self._row(doc_id)
            current = self._body(doc_id, d["version"])
            if body is not None and str(body).strip():
                new = str(body)
            else:
                new = apply_edits(current, edits)
                if append:
                    new = new.rstrip() + "\n\n" + str(append)
            new = clean_markdown(new)
            if not new:
                raise ValueError("the document would be empty")
            if new == current and not summary:
                return self.get(doc_id)
            t = self.now()
            changed = new != current
            self.docs.save(self.user, doc_id, d["version"] + 1 if changed else d["version"], t,
                           clean_text(summary, MAX_SUMMARY) if summary else d["summary"], MAX_VERSIONS,
                           body=new if changed else None, note=clean_text(note or "revised", 300), ask_id=ask_id)
        self._changed()
        return self.get(doc_id)

    def _body(self, doc_id: str, version: int) -> str:
        body = self.docs.body(self.user, doc_id, version)
        if body is None:
            raise ValueError(f"no such version: {version}")
        return body

    def get(self, doc_id: str, version: int | None = None) -> dict:
        with self.lock:
            d = self._row(doc_id)
            v = d["version"] if version is None else int(version)
            body = self._body(doc_id, v)
            versions = self.docs.versions(self.user, doc_id)
            files = self.docs.files(self.user, doc_id)
        return {**{k: d[k] for k in ("id", "title", "summary", "ask_id", "version", "created", "updated")},
                "shown_version": v, "body": body, "tables": len(tables(body)), "versions": versions,
                "files": [{**f, "shown": f["mime"] in SHOWN_TYPES} for f in files]}

    def attach(self, doc_id: str, name: str, data: bytes, mime: str) -> dict:
        """Adds a file to a document (or replaces the one with that name)."""
        name = str(name or "").strip()
        if not FILE_NAME.fullmatch(name):
            raise ValueError(f"a file name is letters, digits, . _ and - (not {name[:60]!r})")
        if len(data) > MAX_FILE:
            raise ValueError(f"{name} is too large (at most {MAX_FILE // 1048576} MB)")
        with self.lock:
            self._row(doc_id)
            have = {f["name"] for f in self.docs.files(self.user, doc_id)}
            if name not in have and len(have) >= MAX_FILES:
                raise ValueError(f"a document holds at most {MAX_FILES} files")
            self.docs.put_file(self.user, doc_id, name, str(mime or "application/octet-stream")[:100], bytes(data),
                               self.now())
        self._changed()
        return {"name": name, "mime": mime, "size": len(data)}

    def file(self, doc_id: str, name: str) -> dict:
        """{name, mime, size, data, shown}: one file of a document."""
        self._row(doc_id)
        f = self.docs.file(self.user, doc_id, str(name or ""))
        if not f:
            raise ValueError(f"no such file: {name}")
        return {**f, "shown": f["mime"] in SHOWN_TYPES}

    def read_text(self, doc_id: str, name: str) -> dict:
        """{name, mime, size, text}: a text file of a document (Ask reads it a page at a time)."""
        f = self.file(doc_id, name)
        if not is_text(f["mime"], f["data"]):
            raise ValueError(f"{f['name']} is not a text file ({f['mime']})")
        text = f["data"].decode("utf-8")
        return {"name": f["name"], "mime": f["mime"], "size": f["size"], "text": text}

    def revise_file(self, doc_id: str, name: str, content: str | None = None, edits: list | None = None,
                    note: str = "", ask_id: str = "") -> dict:
        """Changes a text file of a document: its whole text or find-and-replace edits. The file as it was is kept
        (document_file_history), and the document gets a new version that says what changed."""
        with self.lock:
            d = self._row(doc_id)
            f = self.file(doc_id, name)
            if not is_text(f["mime"], f["data"]):
                raise ValueError(f"{f['name']} is not a text file ({f['mime']}); make a new one with run_code")
            current = f["data"].decode("utf-8")
            new = str(content) if isinstance(content, str) and content.strip() else apply_edits(current, edits)
            if new == current:
                return self.get(doc_id)
            data = new.encode("utf-8")
            if len(data) > MAX_FILE:
                raise ValueError(f"{name} would be too large (at most {MAX_FILE // 1048576} MB)")
            t = self.now()
            self.docs.keep_file(self.user, doc_id, f["name"], d["version"], MAX_VERSIONS)
            self.docs.put_file(self.user, doc_id, f["name"], f["mime"], data, t)
            self.docs.save(self.user, doc_id, d["version"] + 1, t, d["summary"], MAX_VERSIONS,
                           body=self._body(doc_id, d["version"]),
                           note=clean_text(note or f"changed {f['name']}", 300), ask_id=ask_id)
        self._changed()
        return self.get(doc_id)

    def list(self, q: str = "", limit: int = 50, offset: int = 0) -> dict:
        rows, total = self.docs.search(self.user, q.split()[:8], max(1, min(limit, 200)), max(0, offset))
        return {"documents": rows, "total": total}

    def rename(self, doc_id: str, title: str) -> dict:
        title = clean_text(title, MAX_TITLE)
        if not title:
            raise ValueError("a title is needed")
        with self.lock:
            self._row(doc_id)
            self.docs.rename(self.user, doc_id, title, self.now())
        self._changed()
        return self.get(doc_id)

    def restore(self, doc_id: str, version: int) -> dict:
        """Bring back an earlier version, as a new version (nothing is lost)."""
        with self.lock:
            self._row(doc_id)
            old = self._body(doc_id, int(version))
        return self.revise(doc_id, body=old, note=f"restored version {int(version)}")

    def delete(self, doc_id: str) -> None:
        with self.lock:
            self._row(doc_id)
            self.docs.delete(self.user, doc_id)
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
    rows = db.repo("documents").for_snapshot(user)
    for r in rows:
        r["text"] = "\n\n".join(t for t in (r["summary"].strip(), r.pop("body").strip()) if t) or r["title"]
    return rows
