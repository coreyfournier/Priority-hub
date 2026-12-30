"""The repository list: each organization's repositories, as the GitHub and Azure DevOps connectors discover them,
plus what its admins set: whether a repository is collected ("searchable"), whether its code is indexed, aliases, a
description, the project it belongs to, a version label (v1, v2), a status (active, legacy, deprecated, archived),
"same as" for duplicates across sources, and the branch to index.

It belongs to the core, not to a module: connectors collect pull requests and issues from the chosen repositories,
PR reviews read a repository's project and description, and the sources snapshot labels ingested items with it. The
code module (notesearch/modules/code) keeps each repository's code and listens for changes here.

A connector's repositories go to the organization its "organization" setting names, which must be one the person is in.
There is no default: a connector with none set collects no repositories or code, so code never lands in an
organization nobody chose (where its members would see it).
"""
from pathlib import Path

from .repos.repositories import (STATUSES, USER_FIELDS, RepositoryList, SqliteRepositoryList,  # noqa: F401
                                 repo_label)

SOURCE_CONTROL = ("github", "azure_devops")


def open_repositories(db, legacy: Path | None = None) -> RepositoryList:
    """hub.db's repository list. legacy: code.db, whose per-person list from before organizations is moved here once
    (each person's rows to their organization: the owner's to the first one, anyone else's to one made for them)."""
    repos = db.repo("repositories")
    if legacy is not None:
        users = repos.legacy_users(legacy)
        if users:
            mapping = {u: org_for_legacy_user(db, u) for u in users}
            repos.copy_legacy(legacy, mapping.__getitem__)
    return repos


def org_for_legacy_user(db, user: int) -> int:
    """The organization a person's data from before organizations goes to: made (with them as its admin) when needed."""
    from .repos.orgs import FIRST_ORG
    from ..users import OWNER
    orgs = db.repo("orgs")
    if user == OWNER:
        return FIRST_ORG
    org = orgs.org_of_origin(user)
    if org is None:
        name = ((db.user(user) or {}).get("name") or f"User {user}").strip()
        org = orgs.create(f"{name}'s organization", origin_user=user)["id"]
        orgs.set_member(org, user, "admin")
    return org


def connector_org(db, connector: str, user: int) -> int | None:
    """The organization a person's source-control connector collects for: its "organization" setting, when that is one
    of their organizations. None otherwise (unset, or they have left it): nothing is collected until they choose."""
    for c in db.connectors(user):
        if c["name"] == connector:
            want = int((c.get("settings") or {}).get("organization") or 0)
            if want and any(o["id"] == want for o in db.repo("orgs").orgs_of(user)):
                return want
    return None


def check_connector_org(db, name: str, body: dict, user: int) -> None:
    """Saving a source-control connector: its organization (sent, or already set) must be one the person is in."""
    ctype = body.get("type") or db.connector_type(name, user)
    if ctype not in SOURCE_CONTROL:
        return
    want = (body.get("settings") or {}).get("organization")
    if want is None:
        want = next((int((c.get("settings") or {}).get("organization") or 0)
                     for c in db.connectors(user) if c["name"] == name), 0)
    if not isinstance(want, int) or isinstance(want, bool) or \
            not any(o["id"] == want for o in db.repo("orgs").orgs_of(user)):
        raise ValueError("choose the organization this connector's code belongs to (one you're in): "
                         "its members will see that code")


def pin_connector_orgs(db) -> int:
    """Once, for connectors from before the organization had to be chosen: set it to the one they collected for (the
    person's first organization where they are an admin, else their first one), so nothing moves. Returns how many."""
    n = 0
    for u in db.users():
        mine = db.repo("orgs").orgs_of(u["id"])
        if not mine:
            continue
        default = ([o for o in mine if o["role"] == "admin"] or mine)[0]["id"]
        for c in db.connectors(u["id"]):
            if c["type"] in SOURCE_CONTROL and not int((c.get("settings") or {}).get("organization") or 0):
                db.save_connector(c["name"], {"settings": {"organization": default}}, u["id"])
                n += 1
    return n
