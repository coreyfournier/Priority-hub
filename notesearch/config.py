"""Settings from environment variables (set by Docker; a local .env is read for development)."""
import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo


def _load_dotenv(path: Path = Path(".env")) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Config:
    notes_dir: Path
    data_dir: Path
    published_dir: Path
    enrich_dir: Path
    local_dir: Path
    poll_seconds: float
    owner_names: frozenset[str]
    tz: ZoneInfo
    mcp_transport: str
    mcp_port: int
    mcp_token: str
    note_station_users: dict = None  # Note Station account uid -> user; empty: every item is the owner's

    def note_station_user(self, item_id: str) -> int | None:
        """Whose a Note Station item (<uid>_<id>) is, or None to leave it out (a uid nobody was given)."""
        if not self.note_station_users:
            return 1
        return self.note_station_users.get(item_id.split("_", 1)[0])


def _users_map(value: str) -> dict:
    """NOTE_STATION_USERS: "1026=1,1031=2" (Note Station account uid = Priority Hub user)."""
    out = {}
    for part in (value or "").split(","):
        uid, _, user = part.partition("=")
        if uid.strip() and user.strip().isdigit() and int(user) > 0:
            out[uid.strip()] = int(user)
    return out


def load() -> Config:
    _load_dotenv()
    env = os.environ.get
    owners = frozenset(n.strip() for n in env("OWNER_NAMES", "").split(",") if n.strip())
    return Config(
        notes_dir=Path(env("NOTES_DIR", "/notes")),
        data_dir=Path(env("DATA_DIR", "/data")),
        published_dir=Path(env("PUBLISHED_DIR", "/published")),
        enrich_dir=Path(env("ENRICH_DIR", "/enrich")),
        local_dir=Path(env("LOCAL_DIR", "/tmp/notesearch")),
        poll_seconds=float(env("POLL_SECONDS", "15")),
        owner_names=owners,
        tz=ZoneInfo(env("TZ", "UTC") or "UTC"),
        mcp_transport=env("MCP_TRANSPORT", "stdio"),
        mcp_port=int(env("MCP_PORT", "8765")),
        mcp_token=env("MCP_TOKEN", ""),
        note_station_users=_users_map(env("NOTE_STATION_USERS", "")),
    )
