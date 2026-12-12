"""Second source for the indexer: documents published by the hub (ingested items and, when turned on, new notes).

The hub writes /hub/CURRENT -> snapshots/<id>/sources.db with one row per document. This module reads it and turns
each document into notes.db rows: a document plus sections, like a Note Station note.
"""
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

from . import textproc
from .repos import sources_snapshot

PART_CHARS = 3000
KIND_LABELS = {"email": "Email", "chat": "Teams chat", "meeting": "Meeting", "transcript": "Transcript",
               "page": "Confluence", "work_item": "Work item", "pull_request": "Pull request", "document": "Document",
               "note": "Note", "action_note": "Focus notes"}

_VTT_TIME = re.compile(r"^(\d{1,2}:)?\d{2}:\d{2}([.,]\d{1,3})?\s+-->\s+")
_VTT_VOICE = re.compile(r"^<v(?:\.[^ >]*)?\s+([^>]+)>(.*?)(?:</v>)?$")
_SPEAKER_LINE = re.compile(r"^([A-Z][\w.'\-]+(?:,? [A-Z][\w.'\-]+){0,3}):\s+(.+)$")
_MD_HEADING = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")


_MD_LINK = re.compile(r"(?<!!)\[([^\]\n]*)\]\(<?([^)\s>]+)>?\)")
_MD_FENCE = re.compile(r"^\s*(```|~~~)")
_MD_LEAD = re.compile(r"^(?:\s|>|[-*+]\s|\d+[.)]\s|\[[ xX]\]\s)*")
_MD_BOLD = re.compile(r"\*\*(?=\S)(.+?)\*\*|(?<!\w)__(?=\S)(.+?)__(?!\w)")
_MD_ITALIC = re.compile(r"(?<![\w/])_(?=[^\s_])([^_\n]+?)(?<=\S)_(?![\w/])")
_MD_ANY_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
# a backslash the importer (or a person) put before what would be Markdown at the start of a line
_MD_ESCAPE = re.compile(r"^((?:\s|>\s?|[-*+]\s|\d+[.)]\s|\[[ xX]\]\s)*)\\(?=[#>*+\-]|\d+\.\s)")
IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "bmp", "heic", "tif", "tiff"}
NOTE_VERSION = "3"  # a new value reads every Notes-tab note again, once


def note_file_id(name: str) -> str:
    """The attachment id of a note's file: the same for as long as the file keeps its name."""
    return "f" + hashlib.sha1(name.encode()).hexdigest()[:12]


def is_note(row) -> bool:
    """A note of the Notes tab (not a Confluence page or another connector's document)."""
    return row["source_type"] == "notes" if "source_type" in row.keys() else False


def snapshot_id(hub_dir: Path) -> str:
    try:
        return (hub_dir / "CURRENT").read_text().strip()
    except (FileNotFoundError, NotADirectoryError):
        return ""


def _path(hub_dir: Path, snap_id: str) -> Path:
    return hub_dir / "snapshots" / snap_id / "sources.db"


def load(hub_dir: Path, snap_id: str) -> dict[str, dict]:
    return sources_snapshot.docs(_path(hub_dir, snap_id)) if snap_id else {}


def load_overrides(hub_dir: Path, snap_id: str) -> list[dict]:
    """The user's transcript-link decisions (confirm / reject), published by the hub."""
    return sources_snapshot.link_overrides(_path(hub_dir, snap_id)) if snap_id else []


def load_settings(hub_dir: Path, snap_id: str) -> dict[str, str]:
    """What the hub asks of the indexer, e.g. note_station: on or off."""
    return sources_snapshot.settings(_path(hub_dir, snap_id)) if snap_id else {}


def load_marks(hub_dir: Path, snap_id: str) -> dict[tuple[int, str], str]:
    """The user's sensitivity marks, published by the hub: (user_id, doc_id) -> sensitive or clear."""
    return sources_snapshot.marks(_path(hub_dir, snap_id)) if snap_id else {}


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


def _note_line(line: str, files: dict[str, str], links: list) -> str:
    """One line of a note as plain text. Pictures become [image: name, attachment_id=id] (so the text read from them
    joins their section) and links "text (address)"; links collects (address, text)."""
    def image(m):
        name = unquote(m.group(2).strip("<>")).rpartition("/")[2]
        label = m.group(1) or name
        return f"[image: {label}, attachment_id={files[name]}]" if name in files else f"[image: {label}]"

    def link(m):
        text, href = _plain_marks(m.group(1)).strip(), m.group(2)
        if href.startswith("files/"):
            return text or unquote(href).rpartition("/")[2]
        links.append((href, text))
        return f"{text} ({href})" if text and href not in text else href

    line = _MD_ESCAPE.sub(r"\1", line)
    line = re.sub(r"^(\s*)[*+] (?=\[[ xX]\])", r"\1- ", line)
    line = re.sub(r"^(\s*(?:- )?)\[X\]", r"\1[x]", line)
    if line.lstrip().startswith("|"):
        line = line.replace("\\|", "|")
    line = _MD_LINK.sub(link, _MD_IMAGE.sub(image, line))
    return _plain_marks(line)


def _plain_marks(text: str) -> str:
    """Without bold, italic, strike-through and code marks; addresses are left as they are."""
    text = re.sub(r"\*\*\s*\*\*", "", text)
    text = _MD_BOLD.sub(lambda m: m.group(1) or m.group(2), text)
    text = re.sub(r"~~(?=\S)(.+?)~~", r"\1", text)
    text = re.sub(r"`([^`\n]+)`", r"\1", text)
    return "".join(p if i % 2 else _MD_ITALIC.sub(r"\1", p) for i, p in enumerate(re.split(r"(https?://\S+)", text)))


def _note_heading(raw: str, plain: str) -> str:
    """The heading a note's line is, or "": a # heading, or a short line that is mostly bold (how most notes mark
    their meetings; the same rule Note Station's notes had, textproc._heading_cuts)."""
    if m := _MD_ANY_HEADING.match(raw):
        return _plain_marks(m.group(1)).strip().rstrip(":").strip()
    rest = re.sub(r"\*\*\s*\*\*", "", raw[_MD_LEAD.match(raw).end():])
    m = _MD_BOLD.match(rest)
    if not m:
        return ""
    text = plain[_MD_LEAD.match(plain).end():].strip()
    bold = (m.group(1) or m.group(2)).strip()
    if not text or len(text) > textproc.MAX_HEADING_CHARS or not re.search(r"[A-Za-z0-9]", text) \
            or len(bold) < 0.5 * len(text):
        return ""
    return text.rstrip(":").strip()


def note_sections(doc_id: str, body: str, attachments: dict) -> tuple[str, list[textproc.Section]]:
    """(full text, sections) of a Notes-tab note: one section per heading, long ones in parts."""
    files = {a["name"]: att_id for att_id, a in attachments.items()}
    chunks, fenced = [("", [], [])], False  # (heading, lines, links)
    for raw in (body or "").splitlines():
        if _MD_FENCE.match(raw):
            fenced = not fenced
            continue
        if fenced:
            chunks[-1][1].append(raw)
            continue
        if re.fullmatch(r"\s*\|(\s*:?-{3,}:?\s*\|)+\s*", raw):
            continue  # a table's rule
        links = []
        plain = _note_line(raw, files, links)
        if heading := _note_heading(raw, plain):
            chunks.append((heading, [], []))
        chunks[-1][1].append(plain)
        chunks[-1][2].extend(links)
    sections, seen = [], {}
    for heading, lines, links in chunks:
        text = "\n".join(lines).strip()
        if not text:
            continue
        slug = textproc._slug(heading)
        seen[slug] = seen.get(slug, 0) + 1
        base = f"{doc_id}/{slug}~{seen[slug]}"
        parts = textproc._split_long(text)
        for n, part in enumerate(parts, 1):
            sections.append(textproc.Section(
                section_id=base if len(parts) == 1 else f"{base}.p{n}", seq=len(sections), heading=heading, text=part,
                links=links if len(parts) == 1 else [(h, t) for h, t in links if h in part or (t and t in part)]))
    full = "\n".join("\n".join(lines) for _, lines, _ in chunks).strip()
    return full, sections or [textproc.Section(section_id=f"{doc_id}/intro~1", seq=0, heading="", text="")]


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
    if is_note(row):
        return note_sections(doc_id, row["body"], json.loads(row.get("attachments") or "{}"))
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
    note = is_note(row)
    tags = json.loads(row.get("tags") or "[]") if note else []
    textproc.find_people(sections, title, row["container"] if note else container, tags)
    when = row["occurred"] or row["modified"] or 0
    # a note titled "Daily 12/1/26" is about that day, whenever it was written
    mdate = (textproc.meeting_date(title, when, tz) if note else datetime.fromtimestamp(when, tz).date()).isoformat()
    rows = []
    for s in sections:
        s.people |= people
        if row["format"] == "vtt" or kind == "transcript":
            # "Speaker: what they said" lines: everyone who spoke in this part
            s.people |= {m.group(1).strip() for line in s.text.splitlines() if (m := _SPEAKER_LINE.match(line))}
        signal = textproc.without_owner(s.people, owner_names)
        rows.append({
            "section_id": s.section_id, "seq": s.seq, "heading": s.heading,
            "kind": "one_on_one" if note and s.one_on_one else kind, "meeting_date": mdate,
            "signal_people": signal, "people": signal, "text": s.text, "fingerprint": s.fingerprint,
            "links": textproc.section_links(s), "checklist": textproc.checklist_items(s.text),
        })
    doc = {
        "doc_id": row["doc_id"], "user_id": row["user_id"] if "user_id" in row.keys() else 1,
        "source": row["source"], "category": kind, "title": title, "notebook_id": None,
        "notebook": container, "tags": tags, "created": int(row["occurred"] or 0), "modified": row["modified"],
        "meeting_date": mdate, "encrypted": 0, "text": full,
        "attachments": json.loads(row.get("attachments") or "{}") if note else {}, "todo": {}, "url": row["url"],
        "thread": row["thread"] if "thread" in row.keys() else "",
    }
    return doc, rows
