"""The repository list: every repository the GitHub and Azure DevOps connectors discover, plus what is set on the Admin
page: whether it is collected ("searchable"), whether its code is indexed, aliases, a description, the project it
belongs to, a version label (v1, v2), a status (active, legacy, deprecated, archived), "same as" for duplicates across
sources, and the branch to index.

It belongs to the core, not to a module: connectors collect pull requests and issues from the chosen repositories,
PR reviews read a repository's project and description, and the sources snapshot labels ingested items with it. The
code module (notesearch/modules/code) keeps each repository's code and listens for changes here.

The table still lives in code.db, beside the code module's files; it moves to hub.db when repositories belong to
organizations.
"""
import json
from pathlib import Path

STATUSES = ("active", "legacy", "deprecated", "archived")
USER_FIELDS = ("searchable", "index_code", "aliases", "description", "project", "version", "status", "same_as",
               "branch")


def repo_label(r: dict) -> str:
    """A repository as people know it: first alias, else its name; plus version when set."""
    aliases = r["aliases"] if isinstance(r["aliases"], list) else json.loads(r["aliases"] or "[]")
    label = aliases[0] if aliases else r["name"]
    return f"{label} {r['version']}".strip() if r.get("version") else label


# The repository (hub/repos/repositories.py). Imported last: it uses the names above.
from .repos.repositories import RepositoryList, SqliteRepositoryList  # noqa: E402,F401


def open_repositories(path: Path) -> RepositoryList:
    """The implementation in use: SQLite."""
    return SqliteRepositoryList(path)
