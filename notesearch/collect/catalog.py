"""Catalog upload: the catalog crawler's output (enriched project documents, their manifest, and per-project deltas) to
the hub, after a successful crawl. The crawler itself is not touched; run this after it, only when it succeeded:

    python crawl_changed.py --config crawl-config.json && python -m notesearch.collect catalog --hub http://nas.local:8767 --token-file %USERPROFILE%\\.notesearch\\token --config crawl-config.json --org 1

--config is the crawler's own runner config (enrichedDir, deltaDir); --enriched and --deltas name the folders
instead. Only the enriched folder and the delta folder are read. A folder that holds a PR crawl (base.json or
head.json) is refused: PR crawls describe unmerged code.

The hub says which projects it needs (a project whose commit or enriched file changed) and which deltas it hasn't
stored; only those are sent. Running it twice on the same output sends nothing the second time.
"""
import argparse
import hashlib
import json
import logging
import os
import sys
from pathlib import Path

from .base import CollectError, http

log = logging.getLogger("notesearch.collect")
PR_OUTPUT = ("base.json", "head.json", "head.enriched.json")
MAX_DOCUMENT_BYTES = 60_000_000


def folders(config: str | None, enriched: str | None, deltas: str | None) -> tuple[Path, Path | None]:
    if config:
        cfg = json.loads(Path(config).expanduser().read_text(encoding="utf-8"))
        base = Path(config).expanduser().resolve().parent
        resolve = lambda v: (Path(v) if Path(v).is_absolute() else base / v) if v else None
        enriched = enriched or (str(resolve(cfg.get("enrichedDir"))) if cfg.get("enrichedDir") else None)
        deltas = deltas or (str(resolve(cfg.get("deltaDir"))) if cfg.get("deltaDir") else None)
    if not enriched:
        raise CollectError("no enriched folder: give --config (with enrichedDir) or --enriched")
    e = Path(enriched).expanduser()
    d = Path(deltas).expanduser() if deltas else None
    for folder in (e, d):
        if folder is not None and any((folder / n).exists() for n in PR_OUTPUT):
            raise CollectError(f"{folder} holds a PR crawl ({', '.join(PR_OUTPUT)}): not uploaded")
    if not (e / "catalog-manifest.json").exists():
        raise CollectError(f"no catalog-manifest.json in {e}")
    return e, d


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def upload(hub: str, token: str, enriched: Path, deltas: Path | None, org: int) -> dict:
    """Send what the hub needs; returns counts."""
    headers = {"Authorization": f"Bearer {token}"}
    post = lambda what, body, timeout=300: http("POST", f"{hub.rstrip('/')}/ingest/v1/catalog/{what}", headers=headers,
                                                json_body=body, timeout=timeout)
    manifest = json.loads((enriched / "catalog-manifest.json").read_text(encoding="utf-8"))
    projects = []
    listed = manifest.get("projects") or []
    if isinstance(listed, dict):  # the crawler's contract: a map keyed by project name
        listed = [{"name": k, **v} for k, v in listed.items() if isinstance(v, dict)]
    for p in listed:
        if not isinstance(p, dict):
            continue
        f = enriched / str(p.get("file") or f"{p.get('name')}.json")
        if not f.is_file() or f.resolve().parent != enriched.resolve():
            log.warning("catalog: %s has no enriched document (%s): skipped", p.get("name"), f.name)
            continue
        projects.append({**p, "sha256": sha256(f)})
    available = {}
    if deltas is not None and deltas.is_dir():
        for f in deltas.glob("*.delta.json"):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                log.warning("catalog: %s is not JSON: skipped", f.name)
                continue
            available[str(d.get("project") or f.name[:-len(".delta.json")])] = (f, d)
    plan = post("begin", {"org": org, "schemaVersion": manifest.get("schemaVersion"), "projects": projects,
                          "deltas": [{"project": k, "toCommit": d.get("toCommit"), "crawledAt": d.get("crawledAt"),
                                      "hasChanges": d.get("hasChanges")} for k, (_, d) in available.items()]})
    sent = {"projects": 0, "deltas": 0}
    for name in plan.get("projects", []):
        p = next(x for x in projects if x["name"] == name)
        f = enriched / str(p.get("file") or f"{name}.json")
        if f.stat().st_size > MAX_DOCUMENT_BYTES:
            log.warning("catalog: %s is over %d MB: skipped", f.name, MAX_DOCUMENT_BYTES // 1_000_000)
            continue
        post("project", {"sync": plan["sync"], "manifest": p, "document": json.loads(f.read_text(encoding="utf-8"))})
        sent["projects"] += 1
    for name in plan.get("deltas", []):
        f, d = available[name]
        md = f.with_name(f.name[:-len(".json")] + ".md")
        post("delta", {"sync": plan["sync"], "delta": d, "markdown": md.read_text(encoding="utf-8") if md.exists() else ""})
        sent["deltas"] += 1
    done = post("end", {"sync": plan["sync"]})
    return {**sent, **{k: v for k, v in done.items() if k != "ok"}}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m notesearch.collect catalog",
                                description="Upload the catalog crawler's output to the hub (run after a successful crawl).")
    p.add_argument("--hub", default=os.environ.get("HUB_URL", ""), help="hub URL, e.g. http://nas.local:8767")
    p.add_argument("--token-file", default=os.environ.get("INGEST_TOKEN_FILE", ""),
                   help="file holding the ingest token (or set INGEST_TOKEN)")
    p.add_argument("--config", help="the crawler's runner config (crawl-config.json): its enrichedDir and deltaDir")
    p.add_argument("--enriched", help="the enriched folder (catalog-manifest.json and <project>.json)")
    p.add_argument("--deltas", help="the delta folder (<project>.delta.json)")
    p.add_argument("--org", type=int, required=True,
                   help="the id of the organization it belongs to (one you're an admin of; Settings, Organizations)")
    a = p.parse_args(argv)
    from .. import logs
    logs.setup("collector", "%(asctime)s %(levelname)s %(message)s")
    token = os.environ.get("INGEST_TOKEN", "")
    if not token and a.token_file:
        token = Path(a.token_file).expanduser().read_text(encoding="utf-8").strip()
    if not a.hub or not token:
        p.error("--hub and an ingest token (--token-file or INGEST_TOKEN) are required")
    try:
        enriched, deltas = folders(a.config, a.enriched, a.deltas)
        got = upload(a.hub, token, enriched, deltas, a.org)
    except CollectError as e:
        log.error("catalog upload failed: %s", e)
        return 1
    log.info("catalog uploaded: %s", ", ".join(f"{k} {v}" for k, v in got.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
