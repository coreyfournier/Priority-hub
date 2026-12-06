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
    )
