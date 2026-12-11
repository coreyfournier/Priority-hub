"""People who use Priority Hub.

Every per-person row carries a user_id. For now there is one person, the owner (user 1), and every request is theirs:
the search server maps the MCP token and the open web UI to user 1. Signing in comes later; this module is where a
request's user is decided and passed between services, so that only one place changes then.

Between services the user travels in the X-User-Id header, which is trusted only together with an internal token
(ADMIN_TOKEN between the hub and the search server; the enricher's admin token or LLM_TOKEN at the enricher), never
from a browser.
"""
import re

OWNER = 1                      # the first user: the owner, and an admin
SYSTEM = 0                     # settings shared by everyone (models, endpoints) are stored under user 0
HEADER = "x-user-id"           # between internal services, only with ADMIN_TOKEN
SCOPE_KEY = "notesearch.user"  # ASGI scope key the server's auth fills in for its routes and MCP tools
TOKEN_KEY = "notesearch.token"  # and the person's access token the request came with: {token_id, name, permissions}

_SCOPED = re.compile(r"^u(\d+)\.")


def parse(value) -> int | None:
    """A user id from a header or setting, or None when it is not a positive whole number."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def scoped_id(user: int, local_id: str) -> str:
    """An id that is unique across people. The owner's ids are unchanged from before there were users (so nothing is
    renamed or reprocessed); everyone else's start with u<id>."""
    return local_id if user == OWNER else f"u{user}.{local_id}"


def owner_of(scoped: str) -> int:
    """The user an id made by scoped_id belongs to."""
    m = _SCOPED.match(scoped or "")
    return int(m.group(1)) if m else OWNER


def from_scope(scope: dict) -> int:
    """The user the server's auth decided for this request."""
    user = scope.get(SCOPE_KEY)
    if not isinstance(user, int):
        raise PermissionError("no user for this request")
    return user


def headers(user: int, token: str) -> dict:
    """Headers for a call to another internal service on behalf of a user."""
    return {"Authorization": f"Bearer {token}", "X-User-Id": str(user)}
