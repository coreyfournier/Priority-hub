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

MAX_HISTORY = 50
MAX_NOTE_CHARS = 2_000_000
MAX_FILE_BYTES = 25_000_000
# source: where an imported note came from; day and sections: a daily note (its date, and which section is which meeting)
FIELDS = ("title", "notebook", "tags", "created", "modified", "source", "day", "sections")
OPTIONAL = {"source", "day", "sections"}  # written only when set
_ID = re.compile(r"n_[0-9]{8}_[a-z0-9]{6}")
_FILE = re.compile(r"[\w][\w.\- ]{0,120}")


_LIST_CACHE: dict[str, dict[str, tuple]] = {}  # folder -> note id -> ((mtime_ns, size), summary)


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
                "body": body}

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
                       | {"preview": first[:160], "chars": len(n["body"])})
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

    def create(self, data: dict) -> dict:
        now = time.time()
        note_id = f"n_{datetime.now(self.tz):%Y%m%d}_{secrets.token_hex(3)}"
        meta = {"title": "", "notebook": "", "tags": [], "created": now, "modified": now}
        meta.update(self._clean(data))
        with self.lock:
            self._path(note_id).write_text(_front(meta, data.get("body") or ""), encoding="utf-8")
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

    def update(self, note_id: str, data: dict) -> dict:
        """Save changes. base_modified (the version the editor started from) must match, so two editors can't
        silently overwrite each other."""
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
            body = data["body"] if "body" in data else current["body"]
            tmp = path.with_suffix(".tmp")
            tmp.write_text(_front(meta, body), encoding="utf-8")
            tmp.replace(path)
        self.on_change()
        return self.get(note_id)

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
        return [{"version": p.stem, "saved": float(p.stem), "chars": p.stat().st_size}
                for p in sorted(hist.glob("*.md"), reverse=True)] if hist.exists() else []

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
        return target.name

    def file_path(self, note_id: str, name: str) -> Path:
        self._path(note_id)
        name = Path(name or "").name
        path = self.root / "files" / note_id / name
        if not _FILE.fullmatch(name) or not path.is_file():
            raise NoteError("no such file", 404)
        return path

    def for_snapshot(self) -> list[dict]:
        return [self._read(p.stem) for p in self.root.glob("n_*.md")]
