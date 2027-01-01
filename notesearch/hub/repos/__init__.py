"""The hub's repositories (hub.db): one interface per area, and the implementations in use.

HubDB.repo(name) returns the repository for an area; this module is the one place that decides which implementation
that is. Today all are SQLite; another engine would add its classes and a table like SQLITE, chosen by HubDB.
"""
from .activities import ActivityRepository, SqliteActivities  # noqa: F401
from .asks import AskRepository, SqliteAsks  # noqa: F401
from .day import DayLinkRepository, SqliteDayLinks  # noqa: F401
from .digests import DigestRepository, SqliteDigests  # noqa: F401
from .documents import DocumentRepository, SqliteDocuments  # noqa: F401
from .focus import FocusRepository, SqliteFocus  # noqa: F401
from .items import ItemRepository, SqliteItems  # noqa: F401
from .mcp import McpConnectionRepository, SqliteMcpConnections  # noqa: F401
from .memories import MemoryRepository, SqliteMemories  # noqa: F401
from .orgs import OrgRepository, SqliteOrgs  # noqa: F401
from .reports import ReportRunRepository, SqliteReportRuns  # noqa: F401
from .repositories import RepositoryList, SqliteRepositoryList  # noqa: F401
from .reviews import ReviewRepository, SqliteReviews  # noqa: F401
from .tokens import SqliteTokens, TokenRepository  # noqa: F401
from .vault import SqliteVault, VaultRepository  # noqa: F401

SQLITE = {
    "activities": SqliteActivities,
    "asks": SqliteAsks,
    "day_links": SqliteDayLinks,
    "digests": SqliteDigests,
    "documents": SqliteDocuments,
    "focus": SqliteFocus,
    "items": SqliteItems,
    "mcp_connections": SqliteMcpConnections,
    "memories": SqliteMemories,
    "orgs": SqliteOrgs,
    "repositories": SqliteRepositoryList,
    "report_runs": SqliteReportRuns,
    "reviews": SqliteReviews,
    "tokens": SqliteTokens,
    "vault": SqliteVault,
}


def make(name: str, db):
    """The repository for an area, on a SqliteDatabase."""
    try:
        return SQLITE[name](db)
    except KeyError:
        raise KeyError(f"no hub repository named {name!r}") from None
