"""code.db: the repository catalog and the code of allowed repositories, with a trigram full-text index.

- repos: every repository the GitHub and Azure DevOps connectors discover, plus what you set on the Admin page:
  whether it is searchable, whether its code is indexed, aliases, a description, the project it belongs to, a version
  label (v1, v2), a status (active, legacy, deprecated, archived) and "same as" for duplicates across sources.
- files: the default branch's text files of searchable repositories (code fetched by collectors), indexed by an FTS5
  trigram index, so any substring of three or more characters can be found, which suits identifiers.

The whole database is published as a snapshot (a SQLite backup) that the server opens read-only.
"""
import json

STATUSES = ("active", "legacy", "deprecated", "archived")
USER_FIELDS = ("searchable", "index_code", "aliases", "description", "project", "version", "status", "same_as",
               "branch")
MAX_FILE_CHARS = 1_000_000


def repo_label(r: dict) -> str:
    """A repository as people know it: first alias, else its name; plus version when set."""
    aliases = r["aliases"] if isinstance(r["aliases"], list) else json.loads(r["aliases"] or "[]")
    label = aliases[0] if aliases else r["name"]
    return f"{label} {r['version']}".strip() if r.get("version") else label


# code.db's repository (hub/repos/code.py). Imported last: it uses the names above.
from .repos.code import CodeRepository, SqliteCodeStore  # noqa: E402,F401

CodeStore = SqliteCodeStore  # the implementation in use: SQLite, whose FTS5 trigram index does the code search
