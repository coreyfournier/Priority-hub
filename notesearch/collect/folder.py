"""A folder of transcript files: .vtt and .txt (WebVTT or plain), .md, and .docx (e.g. downloaded Teams transcripts),
and PDF documents (their text, page by page; a scanned PDF has no text and is skipped).

Point it at a folder where you save transcripts (or where another tool drops them). New and changed files are sent;
deleted files are removed from search.
"""
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

from .. import pdftext
from .base import CollectError, iso

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DATE_IN_NAME = re.compile(r"(20\d\d)[-_.]?(\d\d)[-_.]?(\d\d)")


def docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        root = ElementTree.fromstring(z.read("word/document.xml"))
    paras = []
    for p in root.iter(f"{_W}p"):
        paras.append("".join(t.text or "" for t in p.iter(f"{_W}t")))
    return "\n".join(paras).strip()


def read(path: Path) -> tuple[str, str]:
    """(format, body)"""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return "markdown", pdftext.to_markdown(pdftext.pages(path))
    if suffix == ".docx":
        return "text", docx_text(path)
    text = path.read_text(encoding="utf-8", errors="replace")
    if suffix == ".vtt" or text.lstrip("﻿").startswith("WEBVTT"):
        return "vtt", text
    if suffix == ".md":
        return "markdown", text
    return "text", text


def run(ctx) -> None:
    s = ctx.settings
    if not s.get("path"):
        raise CollectError("set the folder path on the Admin page")
    root = Path(s["path"]).expanduser()
    if not root.is_dir():
        raise CollectError(f"folder {root} does not exist on this computer")
    seen = ctx.state.setdefault("files", {})
    present = set()
    for pattern in s.get("patterns") or ["*.vtt"]:
        for path in (root.rglob(pattern) if s.get("recursive", True) else root.glob(pattern)):
            if not path.is_file() or path.name.startswith(("~$", ".")):
                continue
            rel = path.relative_to(root).as_posix()
            present.add(rel)
            stat = path.stat()
            sig = f"{stat.st_mtime:.0f}:{stat.st_size}"
            if seen.get(rel) == sig:
                continue
            try:
                fmt, body = read(path)
            except (OSError, zipfile.BadZipFile, ElementTree.ParseError, KeyError, pdftext.PdfError) as e:
                ctx.log(f"skipping {rel}: {e}")
                continue
            is_pdf = path.suffix.lower() == ".pdf"
            if is_pdf and not body:
                ctx.log(f"skipping {rel}: no text in the PDF (a scan?)")
                seen[rel] = sig
                continue
            m = _DATE_IN_NAME.search(path.stem)
            when = datetime.fromtimestamp(stat.st_mtime, timezone.utc)
            if m:
                try:
                    when = datetime(int(m[1]), int(m[2]), int(m[3]), 12, tzinfo=timezone.utc)
                except ValueError:
                    pass
            ctx.emit({
                "id": rel, "kind": "document" if is_pdf else (s.get("kind") or "transcript"),
                "title": re.sub(r"[_\-]+", " ", path.stem).strip(), "body": body, "format": fmt, "url": "",
                "container": root.name, "people": [], "occurred": iso(when),
                "modified": iso(datetime.fromtimestamp(stat.st_mtime, timezone.utc)),
                "metadata": {"file": rel},
            })
            seen[rel] = sig
    gone = [rel for rel in seen if rel not in present]
    ctx.delete(gone)
    for rel in gone:
        del seen[rel]
