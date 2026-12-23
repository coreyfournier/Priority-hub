"""Organizations and their members, in hub.db (see notesearch/access.py for what membership allows).

A person can be in several organizations, with a role in each: admin (manages the organization's members and its
repositories' settings) or member. Being an admin of one organization says nothing about another. The hub's own admin
(users.is_admin) manages every organization."""
from __future__ import annotations

import time
from typing import Protocol

from ...persistence.sqlite import SqliteDatabase
from ...users import OWNER

ROLES = ("admin", "member")
FIRST_ORG = 1  # the owner's data from before organizations became this organization's


class OrgRepository(Protocol):
    version: int  # bumped on every change (the access file is published again)

    def orgs(self) -> list[dict]: ...                       # every organization: id, name, members
    def org(self, org: int) -> dict | None: ...
    def create(self, name: str, origin_user: int | None = None) -> dict: ...
    def rename(self, org: int, name: str) -> dict: ...
    def members(self, org: int) -> list[dict]: ...           # user, name, role
    def set_member(self, org: int, user: int, role: str) -> None: ...  # adds or changes the role
    def remove_member(self, org: int, user: int) -> bool: ...
    def orgs_of(self, user: int) -> list[dict]: ...          # id, name, role: the organizations a person is in
    def memberships(self) -> list[tuple[int, int, str]]: ... # (org, user, role), everyone's
    def org_of_origin(self, user: int) -> int | None: ...    # the organization made from a person's earlier data


SCHEMA = """
CREATE TABLE IF NOT EXISTS orgs (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    created     REAL NOT NULL,
    origin_user INTEGER              -- made from this person's data when organizations came in (else NULL)
);
CREATE TABLE IF NOT EXISTS org_members (
    org_id  INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    role    TEXT NOT NULL DEFAULT 'member',   -- admin or member
    added   REAL NOT NULL,
    PRIMARY KEY (org_id, user_id)
);
CREATE INDEX IF NOT EXISTS org_members_user ON org_members (user_id);
"""


def clean_name(name) -> str:
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
        raise ValueError("an organization's name must be 1-80 characters")
    return name.strip()


class SqliteOrgs:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        db.script(SCHEMA)
        self.version = 0
        if not db.value("SELECT count(*) FROM orgs", default=0):
            # the first organization: the owner's, with the owner as its admin
            with db.tx() as c:
                c.execute("INSERT INTO orgs (id, name, created, origin_user) VALUES (?, 'My organization', ?, ?)",
                          (FIRST_ORG, time.time(), OWNER))
                c.execute("INSERT INTO org_members (org_id, user_id, role, added) VALUES (?, ?, 'admin', ?)",
                          (FIRST_ORG, OWNER, time.time()))

    def _changed(self):
        self.version += 1

    def orgs(self) -> list[dict]:
        return self.db.rows("SELECT o.id, o.name, o.created, (SELECT count(*) FROM org_members m WHERE m.org_id = o.id) "
                            "AS members FROM orgs o ORDER BY o.id")

    def org(self, org: int) -> dict | None:
        return next((o for o in self.orgs() if o["id"] == org), None)

    def create(self, name: str, origin_user: int | None = None) -> dict:
        with self.db.tx() as c:
            org = c.execute("INSERT INTO orgs (name, created, origin_user) VALUES (?, ?, ?)",
                            (clean_name(name), time.time(), origin_user)).lastrowid
        self._changed()
        return self.org(org)

    def rename(self, org: int, name: str) -> dict:
        if not self.db.run("UPDATE orgs SET name = ? WHERE id = ?", (clean_name(name), org)):
            raise KeyError(org)
        self._changed()
        return self.org(org)

    def members(self, org: int) -> list[dict]:
        return self.db.rows("SELECT m.user_id AS user, u.name, m.role, m.added FROM org_members m "
                            "LEFT JOIN users u ON u.id = m.user_id WHERE m.org_id = ? ORDER BY m.user_id", (org,))

    def set_member(self, org: int, user: int, role: str) -> None:
        if role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        if not self.org(org):
            raise KeyError(org)
        self.db.run("INSERT INTO org_members (org_id, user_id, role, added) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (org_id, user_id) DO UPDATE SET role = excluded.role", (org, user, role, time.time()))
        self._changed()

    def remove_member(self, org: int, user: int) -> bool:
        gone = bool(self.db.run("DELETE FROM org_members WHERE org_id = ? AND user_id = ?", (org, user)))
        if gone:
            self._changed()
        return gone

    def orgs_of(self, user: int) -> list[dict]:
        return self.db.rows("SELECT o.id, o.name, m.role FROM org_members m JOIN orgs o ON o.id = m.org_id "
                            "WHERE m.user_id = ? ORDER BY o.id", (user,))

    def memberships(self) -> list[tuple[int, int, str]]:
        return [(r["org_id"], r["user_id"], r["role"])
                for r in self.db.rows("SELECT org_id, user_id, role FROM org_members ORDER BY org_id, user_id")]

    def org_of_origin(self, user: int) -> int | None:
        return self.db.value("SELECT id FROM orgs WHERE origin_user = ? ORDER BY id LIMIT 1", (user,))
