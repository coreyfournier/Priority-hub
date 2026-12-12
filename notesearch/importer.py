"""Import Synology Note Station notes into the Markdown note store (the planned way off Note Station).

    python -m notesearch.importer --from /notes --to /hub-data/import-preview [--report report.json]

Each Note Station note becomes <id>.md in the target folder, in the note store's format (front matter + Markdown),
with its attachments in files/<id>/. The note keeps its notebook, tags and dates, and records where it came from
(source: notestation:<id>), so running the import again updates notes that changed in Note Station instead of
duplicating them; a note edited in the target since it was imported is left alone and reported. Note Station's
standalone to-dos are added to the note they're linked to, or to one "To-dos from Note Station" note. A daily note
(titled "Daily 12/9/26", or with only a date in the "Daily Notes" notebook) gets that day (front matter day:), so the
Day page uses it as the day's note; when a day has two, the first written gets it, and a day that already has a note
in the target keeps that one.

Encrypted notes (their text can't be read) and trashed notes are skipped and listed in the report. Note Station is
only read, never changed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import time
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

from .hub.notes import _front, _parse
from .notestation import NoteStationFiles

STATE = ".import-state.json"   # in the target: Note Station id -> {note_id, signature, modified}
FORMAT = "2"                    # a new value writes every imported note again (unless edited since); 2: daily notes' day
_DAILY = re.compile(r"(?:daily(?:\s+notes?)?\s*[-:]?\s*)?(?:(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})|(\d{4})-(\d{2})-(\d{2}))", re.I)
_SAFE = re.compile(r"[^\w.\- ]+")


# ---------------------------------------------------------------- HTML to Markdown

class _ToMarkdown(HTMLParser):
    """Note Station's HTML (a <div> per line, inline marks, lists, tables, checkbox inputs, images by ref) as Markdown.
    Lines stay lines: Note Station writes each line as a block, and a note's checklists depend on that."""
    BLOCK = {"div", "p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "tr", "li"}

    def __init__(self, image_for):
        super().__init__(convert_charrefs=True)
        self.image_for = image_for          # ref -> (alt, link) or None
        self.lines = [""]
        self.lists = []                     # stack of "ul"/"ol" with item counters
        self.href = None
        self.link_text = []
        self.table = None                   # list of rows (lists of cells) while inside a table
        self.cell = None
        self.pre = False
        self.quote = 0
        self.prefix = ""                    # heading or quote marker for the current line
        self.features = set()

    # writing
    def _out(self, text):
        if self.cell is not None:
            self.cell.append(text)
        elif self.href is not None:
            self.link_text.append(text)
        else:
            self.lines[-1] += text

    def _newline(self):
        if self.cell is not None:
            self.cell.append(" ")
            return
        if self.lines[-1].strip() or self.lines[-1] == "" and len(self.lines) > 1 and self.lines[-2] != "":
            self.lines.append("")
        self.prefix = ""

    def _start_line(self, marker):
        if self.lines[-1].strip():
            self.lines.append("")
        self.lines[-1] = marker

    # parsing
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("div", "p") and self.cell is None and not self.pre:
            if self.lines[-1].strip():
                self.lines.append("")
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._start_line("#" * min(4, int(tag[1]) + 1) + " ")
            self.features.add("headings")
        elif tag == "br":
            if self.cell is not None:
                self.cell.append(" ")
            else:
                self.lines.append("")
        elif tag in ("b", "strong"):
            self._out("**")
        elif tag in ("i", "em"):
            self._out("_")
        elif tag in ("s", "strike", "del"):
            self._out("~~")
        elif tag == "code" and not self.pre:
            self._out("`")
        elif tag == "a":
            self.href = a.get("href") or ""
            self.link_text = []
        elif tag in ("ul", "ol"):
            self.lists.append([tag, 0])
        elif tag == "li":
            depth = max(0, len(self.lists) - 1)
            kind = self.lists[-1] if self.lists else ["ul", 0]
            kind[1] += 1
            self._start_line("  " * depth + ("1. " if kind[0] == "ol" else "- "))
            self.features.add("lists")
        elif tag == "input" and "checkbox" in (a.get("class") or "") + (a.get("type") or ""):
            checked = "checked" in (a.get("class") or "") or "checked" in a
            box = "[x] " if checked else "[ ] "
            line = self.lines[-1]
            if not line.strip():
                self.lines[-1] = "- " + box                 # a checklist line
            elif line.rstrip().endswith(("- ", "-")) or re.fullmatch(r"\s*(- |\d+\. )", line):
                self.lines[-1] = line + box
            else:
                self._out(" " + box.strip())               # a box after the text, as Note Station allows
            self.features.add("checklists")
        elif tag == "img":
            got = self.image_for(a.get("ref"), a.get("src"))
            if got:
                self._out(f"![{got[0]}]({got[1]})")
                self.features.add("images")
        elif tag == "table":
            self.table = []
            self.features.add("tables")
            if self.lines[-1].strip():
                self.lines.append("")
        elif tag == "tr" and self.table is not None:
            self.table.append([])
        elif tag in ("td", "th") and self.table is not None:
            self.cell = []
        elif tag == "pre":
            self.pre = True
            self._start_line("```")
            self.lines.append("")
        elif tag == "blockquote":
            self.quote += 1
        elif tag == "hr":
            self._start_line("---")
            self.lines.append("")

    def handle_endtag(self, tag):
        if tag in ("b", "strong"):
            self._out("**")
        elif tag in ("i", "em"):
            self._out("_")
        elif tag in ("s", "strike", "del"):
            self._out("~~")
        elif tag == "code" and not self.pre:
            self._out("`")
        elif tag == "a" and self.href is not None:
            text, href = "".join(self.link_text).strip(), self.href
            self.href = None
            if href and text and text != href:
                self._out(f"[{text}]({href})")
            else:
                self._out(href or text)
        elif tag in ("ul", "ol") and self.lists:
            self.lists.pop()
        elif tag in ("td", "th") and self.cell is not None and self.table is not None:
            if self.table:
                self.table[-1].append(" ".join("".join(self.cell).split()).replace("|", "\\|"))
            self.cell = None
        elif tag == "table" and self.table is not None:
            rows = [r for r in self.table if r]
            self.table = None
            if rows:
                width = max(len(r) for r in rows)
                rows = [r + [""] * (width - len(r)) for r in rows]
                md = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
                md += ["| " + " | ".join(r) + " |" for r in rows[1:]]
                if self.lines[-1].strip():
                    self.lines.append("")
                self.lines[-1] = md[0]
                self.lines += md[1:] + ["", ""]
        elif tag == "pre":
            self.pre = False
            self.lines.append("```")
            self.lines.append("")
        elif tag == "blockquote":
            self.quote = max(0, self.quote - 1)

    def handle_data(self, data):
        data = data.replace("\xa0", " ")
        if self.pre:
            parts = data.split("\n")
            self.lines[-1] += parts[0]
            for p in parts[1:]:
                self.lines.append(p)
            return
        data = re.sub(r"\s*\n\s*", " ", data)
        if not data.strip() and not self.lines[-1]:
            return
        if self.quote and self.cell is None and self.href is None and not self.lines[-1].startswith(">"):
            self.lines[-1] = "> " * self.quote + self.lines[-1]
        # text that would read as Markdown syntax at the start of a line
        if self.cell is None and self.href is None and not self.lines[-1].strip():
            data = re.sub(r"^(\s*)([#>]|\d+\.\s|[-*+]\s)", lambda m: m.group(1) + "\\" + m.group(2), data)
        self._out(data)

    def markdown(self) -> str:
        out, blank = [], 0
        for line in (l.rstrip() for l in self.lines):
            line = re.sub(r"\*\*(\s*)\*\*", r"\1", line)      # empty bold/italic left by Note Station's markup
            blank = blank + 1 if not line.strip() else 0
            if blank <= 1:
                out.append(line)
        return "\n".join(out).strip() + "\n"


def _kind(line: str) -> str:
    if not line.strip():
        return "blank"
    if re.match(r"\s*([-*+]|\d+\.)\s", line):
        return "list"
    if line.lstrip().startswith("|"):
        return "table"
    if line.startswith(">"):
        return "quote"
    return "text"


def to_commonmark(md: str) -> str:
    """Note Station (and the Markdown editor's preview) treat every line as its own line; standard Markdown joins
    consecutive lines into one paragraph, and folds a line after a list item into that item. Put a blank line
    between lines that stand alone, keeping list items, table rows and quotes together and code blocks as they are."""
    out, fence, prev = [], False, "blank"
    for line in md.split("\n"):
        if line.lstrip().startswith("```"):
            if not fence and prev != "blank":
                out.append("")
            fence = not fence
            out.append(line)
            prev = "text" if not fence else "code"
            continue
        if fence:
            out.append(line)
            continue
        kind = _kind(line)
        if kind != "blank" and prev != "blank" and not (kind == prev and kind in ("list", "table", "quote")):
            out.append("")
        out.append(line)
        prev = kind
    return "\n".join(out)


def html_to_markdown(html: str, image_for=lambda ref, src: None) -> tuple[str, set[str]]:
    p = _ToMarkdown(image_for)
    p.feed(html or "")
    p.close()
    return to_commonmark(p.markdown()), p.features


# ---------------------------------------------------------------- the import

def _note_id(ns_id: str, created: float) -> str:
    """The same Note Station note always gets the same id in the store."""
    day = datetime.fromtimestamp(created or 0, timezone.utc).strftime("%Y%m%d")
    return f"n_{day}_{hashlib.sha1(ns_id.encode()).hexdigest()[:6]}"


def _day_of(title: str, notebook: str) -> str | None:
    """The day a daily note is for (YYYY-MM-DD): its title is "Daily <date>", or just a date in a Daily notebook."""
    title = " ".join((title or "").split())
    m = _DAILY.fullmatch(title)
    if not m or not (title.lower().startswith("daily") or "daily" in (notebook or "").lower()):
        return None
    if m.group(1):
        month, day, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        year += 2000 if year < 100 else 0
    else:
        year, month, day = int(m.group(4)), int(m.group(5)), int(m.group(6))
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _file_name(name: str, used: set[str]) -> str:
    base = _SAFE.sub("_", name or "file").strip(" .")[:100] or "file"
    stem, dot, ext = base.rpartition(".")
    candidate, n = base, 1
    while candidate.lower() in used:
        n += 1
        candidate = f"{stem or base}-{n}{dot}{ext}" if dot else f"{base}-{n}"
    used.add(candidate.lower())
    return candidate


def run(src: Path, dest: Path, log=print) -> dict:
    """Import (or bring up to date) every Note Station note in src into the note folder dest. Returns the report."""
    ns = NoteStationFiles(src)
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "files").mkdir(exist_ok=True)
    state_path = dest / STATE
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    items = {i: it for i in ns.list_ids() if (it := ns.load(i))}
    notebooks = {i: (it.title or "Untitled notebook") for i, it in items.items() if it.category == "notebook"}
    todos = [it for it in items.values() if it.category == "todo" and not it.recycled]
    report = {"started": time.time(), "source": str(src), "target": str(dest), "notes": 0, "new": 0, "updated": 0,
              "unchanged": 0, "edited_since_import": [], "encrypted": [], "trashed": 0, "attachments": 0,
              "missing_attachments": [], "todos": len(todos), "features": {}, "spot_check": [], "daily_notes": 0,
              "days_taken": []}
    todos_by_note = {}
    for t in todos:
        todos_by_note.setdefault(t.todo.get("note_id") or "", []).append(t)
    # daily notes: one per day; a day that already has a note of its own in the target keeps it
    taken = set()
    for p in dest.glob("*.md"):
        m, _ = _parse(p.read_text(encoding="utf-8"))
        if m.get("day") and not str(m.get("source") or "").startswith("notestation:"):
            taken.add(str(m["day"]))
    day_of = {}
    for ns_id, it in sorted(items.items(), key=lambda kv: (kv[1].ctime or 0, kv[0])):
        if it.category != "note" or it.recycled or it.encrypted:
            continue
        day = _day_of(it.title, notebooks.get(it.parent_id or "", ""))
        if day and day in taken:
            report["days_taken"].append(f"{it.title}: {day} already has a daily note")
        elif day:
            taken.add(day)
            day_of[ns_id] = day

    for ns_id, it in sorted(items.items()):
        if it.category != "note":
            continue
        if it.recycled:
            report["trashed"] += 1
            continue
        report["notes"] += 1
        if it.encrypted:
            report["encrypted"].append(it.title or ns_id)
            continue
        signature = f"{ns.signature(ns_id)}|{len(todos_by_note.get(ns_id, []))}|{FORMAT}|{day_of.get(ns_id, '')}"
        prior = state.get(ns_id)
        note_id = prior["note_id"] if prior else _note_id(ns_id, it.ctime)
        path = dest / f"{note_id}.md"
        if prior and path.exists():
            meta, _ = _parse(path.read_text(encoding="utf-8"))
            if abs(float(meta.get("modified") or 0) - float(prior.get("modified") or 0)) > 1e-6:
                report["edited_since_import"].append(it.title or ns_id)   # changed in the new store: left alone
                continue
            if prior.get("signature") == signature:
                report["unchanged"] += 1
                continue

        files_dir = dest / "files" / note_id
        used: set[str] = set()
        by_ref = {}
        for att_id, att in (it.attachments or {}).items():
            stored = att.get("md5") or ""
            source = ns.attachment_file(ns_id, stored) if stored else None
            if not source or not source.exists():
                report["missing_attachments"].append(f"{it.title or ns_id}: {att.get('name')}")
                continue
            name = _file_name(att.get("name") or att_id, used)
            files_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, files_dir / name)
            report["attachments"] += 1
            by_ref[att.get("ref")] = (att.get("name") or name, f"files/{name}", att)

        def image_for(ref, _src, by_ref=by_ref):
            got = by_ref.get(ref)
            return (got[0], got[1]) if got else None

        body, features = html_to_markdown(it.content, image_for)
        # attachments the text doesn't show inline (documents, PDFs): listed at the end
        shown = set(re.findall(r"\]\((files/[^)]+)\)", body))
        extra = [f"- [{v[0]}]({v[1]})" for v in by_ref.values() if v[1] not in shown]
        if extra:
            body = body.rstrip() + "\n\n**Attachments**\n\n" + "\n".join(extra) + "\n"
        linked = todos_by_note.get(ns_id, [])
        if linked:
            body = body.rstrip() + "\n\n## To-dos\n\n" + "\n".join(
                f"- [{'x' if t.todo.get('done') else ' '}] {t.title}" + (f" (due {t.todo['due_date']})" if t.todo.get("due_date") else "")
                for t in linked) + "\n"
        for f in features:
            report["features"][f] = report["features"].get(f, 0) + 1
        meta = {"title": it.title or "Untitled", "notebook": notebooks.get(it.parent_id or "", ""), "tags": it.tags,
                "created": float(it.ctime or it.mtime), "modified": float(it.mtime), "source": f"notestation:{ns_id}"}
        if ns_id in day_of:
            meta["day"] = day_of[ns_id]
            report["daily_notes"] += 1
        path.write_text(_front(meta, body), encoding="utf-8")
        state[ns_id] = {"note_id": note_id, "signature": signature, "modified": meta["modified"]}
        report["updated" if prior else "new"] += 1
        if features & {"tables", "images", "checklists"}:
            report["spot_check"].append({"id": note_id, "title": meta["title"], "features": sorted(features),
                                         "chars": len(body)})

    # standalone to-dos (not linked to a note): one note
    loose = [t for t in todos_by_note.get("", []) + [t for k, v in todos_by_note.items() if k and k not in items for t in v]]
    if loose:
        note_id = "n_00000000_todos0"
        body = "Standalone to-dos imported from Note Station.\n\n" + "\n".join(
            f"- [{'x' if t.todo.get('done') else ' '}] {t.title}" + (f" (due {t.todo['due_date']})" if t.todo.get("due_date") else "")
            for t in sorted(loose, key=lambda t: t.ctime)) + "\n"
        meta = {"title": "To-dos from Note Station", "notebook": "", "tags": [], "created": time.time(),
                "modified": time.time(), "source": "notestation:todos"}
        (dest / f"{note_id}.md").write_text(_front(meta, body), encoding="utf-8")
    state_path.write_text(json.dumps(state, indent=1), encoding="utf-8")
    # the most varied notes first: the best ones to compare with Note Station
    report["spot_check"] = sorted(report["spot_check"], key=lambda n: (-len(n["features"]), -n["chars"]))[:25]
    report["finished"] = time.time()
    log(f"{report['notes']} notes: {report['new']} new, {report['updated']} updated, {report['unchanged']} unchanged, "
        f"{len(report['edited_since_import'])} edited since import (left alone), {len(report['encrypted'])} encrypted "
        f"(skipped), {report['trashed']} in the trash (skipped); {report['attachments']} attachments, "
        f"{len(report['missing_attachments'])} missing; {report['todos']} to-dos; {report['daily_notes']} daily notes")
    return report


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Import Note Station notes into a Markdown note folder")
    ap.add_argument("--from", dest="src", required=True, help="Note Station's folder (read only)")
    ap.add_argument("--to", dest="dest", required=True, help="the note folder to write, e.g. /hub-data/import-preview")
    ap.add_argument("--report", help="also write the report here (JSON)")
    a = ap.parse_args(argv)
    report = run(Path(a.src), Path(a.dest))
    text = json.dumps(report, indent=1, ensure_ascii=False)
    (Path(a.report) if a.report else Path(a.dest) / "import-report.json").write_text(text, encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
