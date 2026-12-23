"""Publishing a snapshot folder that readers on a read-only mount pick up (see ARCHITECTURE.md, "Snapshots").

The writer fills a new folder under <folder>/snapshots, makes it world-readable, then atomically replaces
<folder>/CURRENT with its id. Older snapshots go once they are a few minutes old, so a reader still copying one is not
cut off."""
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

MIN_AGE_TO_DELETE = 600


def prune(snaps: Path, keep_id: str, keep: int) -> None:
    old = sorted(p for p in snaps.iterdir() if p.is_dir() and not p.name.startswith("."))
    for p in old[:-keep]:
        if p.name != keep_id and time.time() - p.stat().st_mtime > MIN_AGE_TO_DELETE:
            shutil.rmtree(p, ignore_errors=True)


def publish(folder: Path, write: Callable[[Path], None], keep: int = 2) -> str:
    """write(tmp) fills a new snapshot; it becomes <folder>/CURRENT. Returns its id."""
    snaps = folder / "snapshots"
    snaps.mkdir(parents=True, exist_ok=True)
    snap_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    tmp = snaps / f".{snap_id}"
    tmp.mkdir()
    try:
        write(tmp)
        for root, dirs, files in os.walk(tmp):
            os.chmod(root, 0o755)
            for f in files:
                os.chmod(os.path.join(root, f), 0o644)
        tmp.rename(snaps / snap_id)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    new = folder / ".CURRENT.tmp"
    new.write_text(snap_id)
    os.chmod(new, 0o644)
    new.replace(folder / "CURRENT")
    prune(snaps, snap_id, keep)
    return snap_id
