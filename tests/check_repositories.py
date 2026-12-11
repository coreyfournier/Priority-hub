"""Database and search-engine access goes through repositories (notesearch/persistence/__init__.py): SQL and Tantivy
live only in repository modules (`repos/` packages) and the engine plumbing (notesearch/persistence/).

NOT_YET lists the modules still to be moved behind repositories. It may only shrink: a module that no longer needs to
be on it fails the check too, so the list stays true."""
import re
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent / "notesearch"
SQL = re.compile(r"\.execute\(|\.executemany\(|\.executescript\(|sqlite3\.connect|^\s*import sqlite3|\.conn\b"
                 r"|^\s*import tantivy|^\s*from tantivy", re.M)
ALLOWED = lambda rel: "/repos/" in f"/{rel}" or rel.startswith("persistence/")

NOT_YET: set[str] = set()

found = set()
for path in PKG.rglob("*.py"):
    rel = path.relative_to(PKG).as_posix()
    if not ALLOWED(rel) and SQL.search(path.read_text(encoding="utf-8")):
        found.add(rel)
new = sorted(found - NOT_YET)
assert not new, f"SQL outside a repository in {new}: add a repository method instead (notesearch/persistence/__init__.py)"
done = sorted(NOT_YET - found)
assert not done, f"{done} no longer touch the database directly: take them off NOT_YET"
print(f"repositories: {len(NOT_YET)} module(s) still to move; no SQL anywhere else")
