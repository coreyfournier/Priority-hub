"""The new note store: one Markdown file per note, with history, a trash and attachments.

Layout under the notes folder (readable without this app, e.g. in any editor or Obsidian):
    <id>.md                       front matter (JSON-encoded values, valid YAML) + Markdown body
    files/<id>/<name>             attachments (pasted images and other files)
    .history/<id>/<modified>.md   earlier versions (the last MAX_HISTORY per note)
    .trash/<id>.md                deleted notes
"""
from __future__ import annotations

import json
import re
import secrets
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

from ..textproc import is_one_on_one_text, one_on_one_name

MAX_HISTORY = 50
MAX_NOTE_CHARS = 2_000_000
MAX_FILE_BYTES = 25_000_000
# source: where an imported note came from; day and sections: a daily note (its date, and which section is which meeting)
# edited_by: who made the change that saved this version ("claude" through the MCP tools; empty for you), so a
# note's history shows which versions came from Claude; edited_token: the access token that made it (see
# hub/tokens.py), so a change can be traced to the agent or integration that made it
FIELDS = ("title", "notebook", "tags", "created", "modified", "source", "day", "sections", "edited_by", "edited_token")
OPTIONAL = {"source", "day", "sections", "edited_by", "edited_token"}  # written only when set
_ID = re.compile(r"n_[0-9]{8}_[a-z0-9]{6}")
_FILE = re.compile(r"[\w][\w.\- ]{0,120}")


_LIST_CACHE: dict[str, dict[str, tuple]] = {}  # folder -> note id -> ((mtime_ns, size), summary)



OPEN_TODO = re.compile(r"^\s*[-*+] \[ \]", re.M)


def note_types(n: dict) -> list[str]:
    """What the Notes list can filter by, worked out like search's kinds: daily (a daily note), one_on_one (a 1:1 by
    its title, notebook or a heading), todo (has an unticked checkbox); note when none of these."""
    out = []
    if n.get("day") or (n.get("notebook") or "").strip().lower() == "daily notes":
        out.append("daily")
    heads = (l.lstrip("#").strip() for l in n.get("body", "").splitlines() if l.startswith("#"))
    if is_one_on_one_text(n.get("title", "")) or is_one_on_one_text(n.get("notebook", "")) or any(one_on_one_name(h) for h in heads):
        out.append("one_on_one")
    if OPEN_TODO.search(n.get("body", "")):
        out.append("todo")
    return out or ["note"]

class NoteError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _front(meta: dict, body: str) -> str:
    head = "\n".join(f"{k}: {json.dumps(meta[k], ensure_ascii=False)}" for k in FIELDS
                     if k in meta and (k not in OPTIONAL or meta[k]))
    return f"---\n{head}\n---\n{body}"


def _parse(text: str) -> tuple[dict, str]:
    meta, body = {}, text
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            for line in text[4:end].splitlines():
                key, _, value = line.partition(":")
                key, value = key.strip(), value.strip()
                if key:
                    try:
                        meta[key] = json.loads(value)
                    except ValueError:
                        meta[key] = value
            body = text[end + 5:]
    return meta, body


class NoteStore:
    def __init__(self, root: Path, tz, on_change=None):
        self.root = root
        self.tz = tz
        self.on_change = on_change or (lambda: None)
        self.lock = threading.RLock()
        for sub in ("files", ".history", ".trash"):
            (root / sub).mkdir(parents=True, exist_ok=True)

    def _path(self, note_id: str) -> Path:
        if not _ID.fullmatch(note_id or ""):
            raise NoteError("unknown note id", 404)
        return self.root / f"{note_id}.md"

    def _read(self, note_id: str) -> dict:
        path = self._path(note_id)
        if not path.exists():
            raise NoteError(f"no note {note_id}", 404)
        meta, body = _parse(path.read_text(encoding="utf-8"))
        return {"id": note_id, "title": meta.get("title", ""), "notebook": meta.get("notebook", ""),
                "tags": meta.get("tags", []), "created": meta.get("created", 0), "modified": meta.get("modified", 0),
                "source": meta.get("source", ""), "day": meta.get("day", ""), "sections": meta.get("sections") or {},
                "edited_by": meta.get("edited_by", ""), "edited_token": meta.get("edited_token", ""), "body": body}

    def list(self) -> list[dict]:
        """Every note's summary, newest first. A file is parsed again only when its size or time changed."""
        cache = _LIST_CACHE.setdefault(str(self.root), {})
        out, seen = [], set()
        for path in self.root.glob("n_*.md"):
            try:
                st = path.stat()
            except OSError:
                continue
            seen.add(path.stem)
            sig = (st.st_mtime_ns, st.st_size)
            hit = cache.get(path.stem)
            if not hit or hit[0] != sig:
                try:
                    n = self._read(path.stem)
                except (NoteError, OSError, UnicodeDecodeError):
                    continue
                first = next((l.strip("# ").strip() for l in n["body"].splitlines() if l.strip()), "")
                hit = (sig, {k: n[k] for k in ("id", "title", "notebook", "tags", "created", "modified", "day")}
                       | {"preview": first[:160], "chars": len(n["body"]), "types": note_types(n)})
                cache[path.stem] = hit
            out.append(hit[1])
        for gone in set(cache) - seen:
            cache.pop(gone, None)
        return sorted(out, key=lambda n: -n["modified"])

    def get(self, note_id: str) -> dict:
        with self.lock:
            n = self._read(note_id)
        n["files"] = sorted(p.name for p in (self.root / "files" / note_id).glob("*")) \
            if (self.root / "files" / note_id).exists() else []
        return n

    def create(self, data: dict, by: str = "", token: str = "") -> dict:
        """A new note. The page may choose the id (in the usual n_YYYYMMDD_xxxxxx form) and the time it was created,
        so a note written offline keeps its link and its time when it reaches the server. Sending the same id again
        (an answer lost on the way back) changes nothing: the note that has it comes back with existed: true, and the
        page compares its created time to tell its own note from another one."""
        now = time.time()
        note_id, created = data.get("id"), data.get("created")
        if note_id is None:
            note_id = f"n_{datetime.now(self.tz):%Y%m%d}_{secrets.token_hex(3)}"
        elif not isinstance(note_id, str) or not _ID.fullmatch(note_id):
            raise NoteError("id must look like n_20261211_a1b2c3")
        if created is None:
            created = now
        elif isinstance(created, bool) or not isinstance(created, (int, float)) or not now - 366 * 86400 <= created <= now + 86400:
            raise NoteError("created must be a time within the last year")
        meta = {"title": "", "notebook": "", "tags": [], "created": float(created), "modified": now, "edited_by": by,
                "edited_token": token}
        meta.update(self._clean(data))
        with self.lock:
            path = self._path(note_id)
            if path.exists():
                return self.get(note_id) | {"existed": True}
            path.write_text(_front(meta, data.get("body") or ""), encoding="utf-8")
        self.on_change()
        return self.get(note_id)

    @staticmethod
    def _clean(data: dict) -> dict:
        out = {}
        if "title" in data:
            if not isinstance(data["title"], str):
                raise NoteError("title must be text")
            out["title"] = data["title"].strip()[:300]
        if "notebook" in data:
            if not isinstance(data["notebook"], str):
                raise NoteError("notebook must be text")
            out["notebook"] = data["notebook"].strip()[:120]
        if "tags" in data:
            tags = data["tags"]
            if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
                raise NoteError("tags must be a list of words")
            out["tags"] = sorted({t.strip()[:60] for t in tags if t.strip()})[:50]
        if "body" in data and (not isinstance(data["body"], str) or len(data["body"]) > MAX_NOTE_CHARS):
            raise NoteError("body must be text of at most 2,000,000 characters")
        return out

    def update(self, note_id: str, data: dict, by: str = "", token: str = "") -> dict:
        """Save changes. base_modified (the version the editor started from) must match, so two editors can't
        silently overwrite each other. The version before goes into the history."""
        with self.lock:
            current = self._read(note_id)
            base = data.get("base_modified")
            if base is not None and abs(float(base) - float(current["modified"])) > 1e-6:
                raise NoteError("This note was changed elsewhere since you opened it. Reload to see the latest "
                                "version; your text is still in the editor.", 409)
            path = self._path(note_id)
            hist = self.root / ".history" / note_id
            hist.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, hist / f"{current['modified']:.3f}.md")
            for old in sorted(hist.glob("*.md"))[:-MAX_HISTORY]:
                old.unlink(missing_ok=True)
            meta = {k: current[k] for k in FIELDS if k in current}
            meta.update(self._clean(data))
            meta["modified"] = max(time.time(), float(current["modified"]) + 0.001)
            meta["edited_by"] = by
            meta["edited_token"] = token
            body = data["body"] if "body" in data else current["body"]
            tmp = path.with_suffix(".tmp")
            tmp.write_text(_front(meta, body), encoding="utf-8")
            tmp.replace(path)
        self.on_change()
        return self.get(note_id)

    def append(self, note_id: str, text: str, heading: str = "", by: str = "", token: str = "") -> dict:
        """Add text at the end of the note, or at the end of the section under heading (a new "## heading" at the
        end when the note has none). Nothing already in the note changes."""
        if not isinstance(text, str) or not text.strip():
            raise NoteError("text must not be empty")
        heading = (heading or "").strip().lstrip("#").strip()
        with self.lock:
            body = self._read(note_id)["body"]
            lines = body.rstrip("\n").split("\n") if body.strip() else []
            new = text.strip("\n").split("\n")
            start, level = None, 0
            for i, line in enumerate(lines):
                m = re.match(r"^(#{1,6})\s+(.*?)\s*$", line)
                if m and heading and m.group(2).rstrip("#").strip().lower() == heading.lower():
                    start, level = i, len(m.group(1))
                    break
            if start is not None:
                end = next((j for j in range(start + 1, len(lines))
                            if re.match(r"^#{1,%d}\s" % level, lines[j])), len(lines))  # the next heading at its level or above
                while end > start + 1 and not lines[end - 1].strip():
                    end -= 1  # after the section's last line, before its trailing blank lines
                lines[end:end] = new
            else:
                if heading:
                    new = [f"## {heading}", *new]
                if lines and lines[-1].strip():
                    lines.append("")
                lines += new
            return self.update(note_id, {"body": "\n".join(lines) + "\n"}, by=by, token=token)

    def replace_text(self, note_id: str, old: str, new: str, by: str = "", token: str = "") -> dict:
        """Change one exact passage. It must occur exactly once, so an edit made from an old copy of the note, or
        one that could land in two places, fails instead of changing the wrong text."""
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise NoteError("old_text must not be empty")
        with self.lock:
            body = self._read(note_id)["body"]
            count = body.count(old)
            if count != 1:
                raise NoteError("old_text is not in the note; read it again" if not count else
                                f"old_text is in the note {count} times; include more text around it", 409)
            return self.update(note_id, {"body": body.replace(old, new, 1)}, by=by, token=token)

    def delete(self, note_id: str) -> None:
        with self.lock:
            path = self._path(note_id)
            if not path.exists():
                raise NoteError(f"no note {note_id}", 404)
            shutil.move(str(path), str(self.root / ".trash" / path.name))
        self.on_change()

    def history(self, note_id: str) -> list[dict]:
        self._path(note_id)
        hist = self.root / ".history" / note_id
        out = []
        for p in sorted(hist.glob("*.md"), reverse=True) if hist.exists() else []:
            meta, _ = _parse(p.read_text(encoding="utf-8", errors="replace"))
            out.append({"version": p.stem, "saved": float(p.stem), "chars": p.stat().st_size,
                        "by": meta.get("edited_by", ""), "token": meta.get("edited_token", "")})
        return out

    def version(self, note_id: str, version: str) -> dict:
        self._path(note_id)
        if not re.fullmatch(r"[0-9]+\.[0-9]+", version or ""):
            raise NoteError("unknown version", 404)
        path = self.root / ".history" / note_id / f"{version}.md"
        if not path.exists():
            raise NoteError("unknown version", 404)
        meta, body = _parse(path.read_text(encoding="utf-8"))
        return {"id": note_id, "version": version, "title": meta.get("title", ""), "body": body}

    def save_file(self, note_id: str, name: str, data: bytes) -> str:
        self._read(note_id)
        name = Path(name or "").name
        if not _FILE.fullmatch(name):
            raise NoteError("file name may use letters, digits, spaces, '.', '-' and '_'")
        if len(data) > MAX_FILE_BYTES:
            raise NoteError("files may be at most 25 MB")
        folder = self.root / "files" / note_id
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / name
        stem, suffix, n = target.stem, target.suffix, 1
        while target.exists():
            n += 1
            target = folder / f"{stem}-{n}{suffix}"
        target.write_bytes(data)
        self.on_change()  # its text and pictures are searched
        return target.name

    def file_path(self, note_id: str, name: str) -> Path:
        self._path(note_id)
        name = Path(name or "").name
        path = self.root / "files" / note_id / name
        if not _FILE.fullmatch(name) or not path.is_file():
            raise NoteError("no such file", 404)
        return path

    def files_of(self, note_id: str) -> list[Path]:
        folder = self.root / "files" / note_id
        return sorted(p for p in folder.glob("*") if p.is_file()) if folder.exists() else []

    def for_snapshot(self) -> list[dict]:
        return [self._read(p.stem) for p in self.root.glob("n_*.md")]
