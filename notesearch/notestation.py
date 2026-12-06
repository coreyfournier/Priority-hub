"""Read Note Station items straight from its data folder (read-only).

Layout (DSM 7.2.2): one folder per item, `<uid>_<id>/`, holding `basic.json`, `metatext.json`, `git_info.json`,
`version/text/<encoded field name>` (one JSON value per field) and `metabinary/<encoded name>` (attachment files).
Field file names are the base64 of the field name with every character other than A-Z and 0-9 written as
`{ascii code}`.
"""
import base64
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

ROOT_SUFFIX = "_#00000000"  # parent_id of notebooks, to-dos and trashed items
DEFAULT_NOTEBOOK_NAME = "My Notebook"


def encode_name(name: str) -> str:
    raw = base64.b64encode(name.encode()).decode()
    return re.sub(r"[^A-Z0-9]", lambda m: "{%d}" % ord(m.group()), raw)


def decode_name(name: str) -> str:
    return base64.b64decode(re.sub(r"\{(\d+)\}", lambda m: chr(int(m.group(1))), name)).decode()


@dataclass
class Item:
    id: str
    category: str  # note, notebook or todo
    parent_id: str | None
    ctime: int
    mtime: float
    title: str = ""
    content: str = ""  # HTML
    tags: list[str] = field(default_factory=list)
    attachments: dict = field(default_factory=dict)
    encrypted: bool = False
    recycled: bool = False
    preset: bool = False
    todo: dict = field(default_factory=dict)  # metatext of a to-do: title, done, complete, due_date, note_id


class NoteStationFiles:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def list_ids(self) -> list[str]:
        return sorted(p.name for p in self.root.iterdir() if p.is_dir() and not p.name.startswith("_"))

    def signature(self, item_id: str) -> str:
        """Changes whenever Note Station saves the item."""
        parts = []
        for name in ("basic.json", "git_info.json", "metatext.json"):
            try:
                st = (self.root / item_id / name).stat()
                parts.append(f"{st.st_mtime_ns}:{st.st_size}")
            except FileNotFoundError:
                parts.append("-")
        return "|".join(parts)

    def _field(self, item_id: str, name: str, default=None):
        path = self.root / item_id / "version" / "text" / encode_name(name)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return default

    def load(self, item_id: str) -> Item | None:
        folder = self.root / item_id
        try:
            basic = json.loads((folder / "basic.json").read_text(encoding="utf-8"))["basic"]
        except (FileNotFoundError, KeyError, json.JSONDecodeError):
            return None
        mtime = max((folder / n).stat().st_mtime for n in ("basic.json", "git_info.json", "metatext.json")
                    if (folder / n).exists())
        item = Item(id=item_id, category=basic.get("category", "note"), parent_id=basic.get("parent_id"),
                    ctime=int(basic.get("ctime") or 0), mtime=mtime)
        item.title = self._field(item_id, "title", "") or ""
        item.content = self._field(item_id, "content", "") or ""
        item.tags = [t for t in (self._field(item_id, "tag", []) or []) if isinstance(t, str) and t.strip()]
        item.attachments = self._field(item_id, "attachment", {}) or {}
        item.encrypted = bool(self._field(item_id, "encrypt", False))
        item.recycled = bool(self._field(item_id, "recycle", False))
        item.preset = bool(self._field(item_id, "preset", False))
        if item.category == "todo":
            try:
                item.todo = json.loads((folder / "metatext.json").read_text(encoding="utf-8")).get("metatext", {})
            except (FileNotFoundError, json.JSONDecodeError):
                item.todo = {}
            item.title = item.todo.get("title", "") or item.title
        return item

    def attachment_file(self, item_id: str, stored_name: str) -> Path:
        """Path of an attachment file; stored_name is the attachment's md5 or thumb value."""
        return self.root / item_id / "metabinary" / encode_name(stored_name)
