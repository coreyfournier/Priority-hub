"""code.db: the repository catalog and the code of allowed repositories, and the code search index beside it.

- repos: every repository the GitHub and Azure DevOps connectors discover, plus what you set on the Admin page:
  whether it is searchable, whether its code is indexed, aliases, a description, the project it belongs to, a version
  label (v1, v2), a status (active, legacy, deprecated, archived) and "same as" for duplicates across sources.
- files: the default branch's text files of searchable repositories (code fetched by collectors), also kept in the
  code search index (repos/code_index.py), where any piece of three or more characters can be found, which suits
  identifiers.

The whole database is published as a snapshot (a SQLite backup) that the server opens read-only.
"""
import json
from pathlib import Path

STATUSES = ("active", "legacy", "deprecated", "archived")
USER_FIELDS = ("searchable", "index_code", "aliases", "description", "project", "version", "status", "same_as",
               "branch")
MAX_FILE_CHARS = 1_000_000


def repo_label(r: dict) -> str:
    """A repository as people know it: first alias, else its name; plus version when set."""
    aliases = r["aliases"] if isinstance(r["aliases"], list) else json.loads(r["aliases"] or "[]")
    label = aliases[0] if aliases else r["name"]
    return f"{label} {r['version']}".strip() if r.get("version") else label


# code.db's repository (hub/repos/code.py) and the search index. Imported last: it uses the names above.
from .repos.code import CodeRepository, SqliteCodeStore  # noqa: E402,F401


class CodeStore(SqliteCodeStore):
    """The implementations in use: code.db in SQLite, searched through a Tantivy index in the folder beside it."""

    def __init__(self, path: Path):
        from ..repos.code_index import TantivyCodeIndex
        super().__init__(path, TantivyCodeIndex(path.parent / "code-index"))
