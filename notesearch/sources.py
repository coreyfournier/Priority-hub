"""Second source for the indexer: documents published by the hub (ingested items and, when turned on, new notes).

The hub writes /hub/CURRENT -> snapshots/<id>/sources.db with one row per document. This module reads it and turns
each document into notes.db rows: a document plus sections, like a Note Station note.
"""
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from . import textproc

PART_CHARS = 3000
KIND_LABELS = {"email": "Email", "chat": "Teams chat", "meeting": "Meeting", "transcript": "Transcript",
               "page": "Confluence", "work_item": "Work item", "pull_request": "Pull request", "document": "Document",
               "note": "Note", "action_note": "Focus notes"}

_VTT_TIME = re.compile(r"^(\d{1,2}:)?\d{2}:\d{2}([.,]\d{1,3})?\s+-->\s+")
_VTT_VOICE = re.compile(r"^<v(?:\.[^ >]*)?\s+([^>]+)>(.*?)(?:</v>)?$")
_SPEAKER_LINE = re.compile(r"^([A-Z][\w.'\-]+(?:,? [A-Z][\w.'\-]+){0,3}):\s+(.+)$")
_MD_HEADING = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")


def snapshot_id(hub_dir: Path) -> str:
    try:
        return (hub_dir / "CURRENT").read_text().strip()
    except (FileNotFoundError, NotADirectoryError):
        return ""


def load(hub_dir: Path, snap_id: str) -> dict[str, sqlite3.Row]:
    if not snap_id:
        return {}
    path = hub_dir / "snapshots" / snap_id / "sources.db"
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return {r["doc_id"]: r for r in conn.execute("SELECT * FROM docs")}
    finally:
        conn.close()


def load_overrides(hub_dir: Path, snap_id: str) -> list[dict]:
    """The user's transcript-link decisions (confirm / reject), published by the hub."""
    if not snap_id:
        return []
    path = hub_dir / "snapshots" / snap_id / "sources.db"
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True)
    try:
        try:
            rows = conn.execute("SELECT user_id, transcript_id, section_id, action FROM link_overrides").fetchall()
        except sqlite3.OperationalError:  # a snapshot from before users: they're the owner's
            rows = conn.execute("SELECT 1, transcript_id, section_id, action FROM link_overrides").fetchall()
        return [{"user_id": r[0], "transcript_id": r[1], "section_id": r[2], "action": r[3]} for r in rows]
    except sqlite3.Error:
        return []  # a snapshot from before link decisions existed
    finally:
        conn.close()


def load_marks(hub_dir: Path, snap_id: str) -> dict[tuple[int, str], str]:
    """The user's sensitivity marks, published by the hub: (user_id, doc_id) -> sensitive or clear."""
    if not snap_id:
        return {}
    path = hub_dir / "snapshots" / snap_id / "sources.db"
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        return {}
    try:
        return {(r[0], r[1]): r[2] for r in conn.execute("SELECT user_id, doc_id, mark FROM sensitivity_marks")}
    except sqlite3.Error:
        return {}  # a snapshot from before marks existed
    finally:
        conn.close()


# ---------------------------------------------------------------- formats to text

def vtt_to_lines(vtt: str) -> list[tuple[str, str, str]]:
    """WebVTT -> [(timestamp, speaker, text)], merging consecutive cues by the same speaker."""
    out: list[list[str]] = []
    stamp = ""
    for raw in vtt.splitlines():
        line = raw.strip()
        if not line or line == "WEBVTT" or line.isdigit() or line.startswith(("NOTE", "STYLE")):
            continue
        if _VTT_TIME.match(line):
            stamp = line.split("-->")[0].strip().split(".")[0].split(",")[0]
            continue
        speaker, text = "", line
        if m := _VTT_VOICE.match(line):
            speaker, text = m.group(1).strip(), re.sub(r"</?[^>]+>", "", m.group(2)).strip()
        elif m := _SPEAKER_LINE.match(line):
            speaker, text = m.group(1).strip(), m.group(2).strip()
        if not text:
            continue
        if out and out[-1][1] == speaker and speaker:
            out[-1][2] += " " + text
        else:
            out.append([stamp, speaker, text])
    return [tuple(x) for x in out]


def looks_like_transcript(text: str) -> bool:
    """A file of timed cues ("00:01:02 --> 00:01:05") or of "Speaker: words" lines."""
    lines = [l.strip() for l in text.splitlines()[:400] if l.strip()]
    if len(lines) < 6:
        return False
    cues = sum(1 for l in lines if _VTT_TIME.match(l))
    speakers = sum(1 for l in lines if _SPEAKER_LINE.match(l) or _VTT_VOICE.match(l))
    return cues >= 3 or speakers >= max(5, len(lines) // 3)


def markdown_to_text(md: str) -> str:
    """Markdown stays readable as text; images become [image: name] markers and checkboxes keep [ ]/[x]."""
    text = _MD_IMAGE.sub(lambda m: f"[image: {m.group(1) or Path(m.group(2)).name}]", md)
    text = re.sub(r"^(\s*)[*+] \[([ xX])\]", lambda m: f"{m.group(1)}- [{m.group(2).lower()}]", text, flags=re.M)
    text = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), text)
    return text


def body_text(row) -> str:
    fmt, body = row["format"], row["body"]
    if fmt == "html":
        return textproc.html_to_text(body)
    if fmt == "vtt":
        return "\n".join(f"{s}: {t}" if s else t for _st, s, t in vtt_to_lines(body))
    if fmt == "markdown":
        return markdown_to_text(body)
    return body.strip()


# ---------------------------------------------------------------- documents to sections

def _parts(text: str, size: int = PART_CHARS) -> list[str]:
    parts, current, n = [], [], 0
    for line in text.splitlines():
        if n + len(line) > size and current:
            parts.append("\n".join(current))
            current, n = [], 0
        current.append(line)
        n += len(line) + 1
    if current:
        parts.append("\n".join(current))
    return [p.strip() for p in parts if p.strip()] or [""]


def sections_for(row) -> tuple[str, list[textproc.Section]]:
    """(full text, sections) for one hub document."""
    doc_id, kind = row["doc_id"], row["kind"]
    sections = []
    if row["format"] == "vtt":
        lines = vtt_to_lines(row["body"])
        full = "\n".join(f"{s}: {t}" if s else t for _st, s, t in lines)
        chunk, size, start = [], 0, ""
        for stamp, speaker, text in lines:
            line = f"{speaker}: {text}" if speaker else text
            if size + len(line) > PART_CHARS and chunk:
                sections.append((f"Part {len(sections) + 1} ({start})" if start else f"Part {len(sections) + 1}",
                                 "\n".join(chunk)))
                chunk, size = [], 0
            if not chunk:
                start = stamp
            chunk.append(line)
            size += len(line) + 1
        if chunk:
            sections.append((f"Part {len(sections) + 1} ({start})" if start else f"Part {len(sections) + 1}",
                             "\n".join(chunk)))
    elif row["format"] == "markdown":
        full = markdown_to_text(row["body"])
        heading, buf = "", []
        for line in full.splitlines():
            if m := _MD_HEADING.match(line):
                if buf and "\n".join(buf).strip():
                    sections += [(heading, p) for p in _parts("\n".join(buf))]
                heading, buf = m.group(2).strip(), [line]
            else:
                buf.append(line)
        if buf and "\n".join(buf).strip():
            sections += [(heading, p) for p in _parts("\n".join(buf))]
    else:
        full = body_text(row)
        sections = [("", p) for p in _parts(full)]
    if not sections:
        sections = [("", "")]
    out, used = [], {}
    for seq, (heading, text) in enumerate(sections):
        slug = textproc._slug(heading) if heading else "intro"
        used[slug] = used.get(slug, 0) + 1
        out.append(textproc.Section(section_id=f"{doc_id}/{slug}~{used[slug]}", seq=seq, heading=heading,
                                    text=text))
    return full, out


def document(row, tz, owner_names: list[str]) -> tuple[dict, list[dict]]:
    """notes.db rows (document, sections) for a hub document."""
    full, sections = sections_for(row)
    title, kind = row["title"] or "(untitled)", row["kind"]
    container = row["container"] or KIND_LABELS.get(kind, kind)
    people = set(json.loads(row["people"] or "[]"))
    textproc.find_people(sections, title, container, [])
    mdate = datetime.fromtimestamp(row["occurred"] or row["modified"] or 0, tz).date().isoformat()
    rows = []
    for s in sections:
        s.people |= people
        if row["format"] == "vtt" or kind == "transcript":
            # "Speaker: what they said" lines: everyone who spoke in this part
            s.people |= {m.group(1).strip() for line in s.text.splitlines() if (m := _SPEAKER_LINE.match(line))}
        signal = textproc.without_owner(s.people, owner_names)
        rows.append({
            "section_id": s.section_id, "seq": s.seq, "heading": s.heading, "kind": kind, "meeting_date": mdate,
            "signal_people": signal, "people": signal, "text": s.text, "fingerprint": s.fingerprint,
            "links": textproc.section_links(s), "checklist": textproc.checklist_items(s.text),
        })
    doc = {
        "doc_id": row["doc_id"], "user_id": row["user_id"] if "user_id" in row.keys() else 1,
        "source": row["source"], "category": kind, "title": title, "notebook_id": None,
        "notebook": container, "tags": [], "created": int(row["occurred"] or 0), "modified": row["modified"],
        "meeting_date": mdate, "encrypted": 0, "text": full, "attachments": {}, "todo": {}, "url": row["url"],
        "thread": row["thread"] if "thread" in row.keys() else "",
    }
    return doc, rows
