"""What a person may see in the modules' shared data: their scope.

Today a person sees everything in every organization they are a member of. A scope also carries an allow-list of
resources per kind (for example only some repositories) and the kinds of attributes they may not see (for example PII
flags or ownership in the catalog). Both are empty for now; restricting someone later fills them from grants, without
changing the code that asks for a scope: modules take a Scope, never a bare user id, for organization data.

The hub works out scopes from hub.db. The search server reads the access file the hub publishes
(<HUB_PUBLISHED_DIR>/access.json: organizations and their members), so both decide the same way.
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .users import OWNER

ACCESS_FILE = "access.json"


@dataclass(frozen=True)
class Scope:
    user: int
    orgs: tuple[int, ...]                              # organizations whose data the person sees
    org_names: dict = field(default_factory=dict)      # id -> name, for showing where a result came from
    admin_of: tuple[int, ...] = ()                     # organizations they manage
    resources: dict = field(default_factory=dict)      # kind -> frozenset of allowed ids; a kind not here: all
    hidden: frozenset = frozenset()                    # attribute kinds they may not see

    def sees(self, org: int, kind: str = "", resource: str = "") -> bool:
        if org not in self.orgs:
            return False
        allowed = self.resources.get(kind)
        return allowed is None or f"{org}:{resource}" in allowed

    def shows(self, attribute_kind: str) -> bool:
        return attribute_kind not in self.hidden

    def manages(self, org: int) -> bool:
        return org in self.admin_of


def scope_from(user: int, memberships, org_names: dict, hub_admin: bool = False) -> Scope:
    """memberships: (org, user, role) rows. A hub admin manages every organization they belong to and every other."""
    mine = [(o, role) for o, u, role in memberships if u == user]
    orgs = tuple(sorted(o for o, _ in mine))
    admin = tuple(sorted(org_names if hub_admin else (o for o, role in mine if role == "admin")))
    return Scope(user=user, orgs=orgs, org_names={o: org_names.get(o, "") for o in orgs}, admin_of=admin)


def hub_scope(db, user: int) -> Scope:
    """A person's scope, worked out from hub.db (in the hub)."""
    orgs = db.repo("orgs")
    names = {o["id"]: o["name"] for o in orgs.orgs()}
    return scope_from(user, orgs.memberships(), names, bool((db.user(user) or {}).get("admin")))


def access_document(db) -> dict:
    """What the hub publishes for the search server."""
    orgs = db.repo("orgs")
    return {"orgs": [{"id": o["id"], "name": o["name"]} for o in orgs.orgs()],
            "members": [[o, u, role] for o, u, role in orgs.memberships()],
            "admins": [u["id"] for u in db.users() if u["admin"]]}


# ------------------------------------------------------------------ in the search server

_cache = {"mtime": None, "doc": None}
_lock = threading.Lock()


def _published() -> Path:
    return Path(os.environ.get("HUB_PUBLISHED_DIR", "/hub-published")) / ACCESS_FILE


def _document() -> dict:
    path = _published()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        # not published yet (a hub from before organizations): the owner's data is the first organization's
        return {"orgs": [{"id": 1, "name": ""}], "members": [[1, OWNER, "admin"]], "admins": [OWNER]}
    with _lock:
        if _cache["mtime"] != mtime:
            _cache["doc"], _cache["mtime"] = json.loads(path.read_text(encoding="utf-8")), mtime
        return _cache["doc"]


def scope(user: int) -> Scope:
    """A person's scope, from the access file the hub published (in the search server)."""
    doc = _document()
    names = {o["id"]: o["name"] for o in doc.get("orgs", [])}
    return scope_from(user, [tuple(m) for m in doc.get("members", [])], names, user in doc.get("admins", []))
