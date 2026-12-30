"""The collector loop: fetch this collector's connectors from the hub, run each when due, push items, report status."""
import argparse
import json
import logging
import os
import platform
import re
import sys
import time
import traceback
from pathlib import Path

from . import azure_devops, confluence, folder, github, graph, outlook_com, zoom
from .base import CollectError, Context, NeedsSignIn, http

VERSION = "2"  # run from the hub's own code (no PACKAGE_VERSION); "1" was every collector before versions
CONNECTORS = {"graph": graph.run, "outlook_com": outlook_com.run, "zoom": zoom.run,
              "transcript_folder": folder.run, "confluence": confluence.run, "azure_devops": azure_devops.run,
              "github": github.run}
log = logging.getLogger("notesearch.collect")


def package_version() -> str:
    """The version of the package this collector was installed from (PACKAGE_VERSION in the install folder), or
    VERSION when it runs from the hub's own code."""
    try:
        v = (Path(__file__).resolve().parents[2] / "PACKAGE_VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return VERSION
    return v if re.fullmatch(r"[0-9a-f]{12}", v) else VERSION


def prompt_versions(folder: Path | None = None) -> str:
    """The agents set up on this computer by install-tasks.ps1, each with its prompt's fingerprint ("unknown" for a
    prompt installed before fingerprints were saved): "teams=3f9a2c...,zoom=unknown"."""
    folder = folder or Path.home() / ".notesearch" / "agents"
    out = []
    for f in sorted(folder.glob("*.md")) if folder.is_dir() else []:
        if not re.fullmatch(r"[a-z0-9\-]{1,30}", f.stem):
            continue
        try:
            fp = (folder / f"{f.stem}.version").read_text(encoding="utf-8").strip()
        except OSError:
            fp = ""
        out.append(f"{f.stem}={fp if re.fullmatch(r'[0-9a-f]{12}', fp) else 'unknown'}")
    return ",".join(out)


class Hub:
    def __init__(self, url: str, token: str):
        self.url, self.headers = url.rstrip("/"), {"Authorization": f"Bearer {token}"}

    def config(self, name: str) -> list[dict]:
        r = http("GET", f"{self.url}/ingest/v1/config", headers=self.headers,
                 params={"collector": name, "version": package_version(), "prompts": prompt_versions(),
                         "platform": f"{platform.system()} {platform.release()}"})
        return r.get("connectors", [])

    def send(self, what: str, body: dict) -> dict:
        r = http("POST", f"{self.url}/ingest/v1/{what}", headers=self.headers, json_body=body, timeout=120)
        if what == "items" and r.get("rejected"):
            log.warning("hub rejected %d item(s), e.g. %s", len(r["rejected"]), r["rejected"][0])
        return r

    def status(self, connector: str, collector: str, ok, message: str, items_sent: int, prompt=None) -> None:
        try:
            self.send("status", {"connector": connector, "collector": collector, "ok": ok, "message": message,
                                 "items_sent": items_sent, "auth_prompt": prompt})
        except CollectError as e:
            log.warning("could not report status: %s", e)


class StateFile:
    """Per-connector state (cursors and sign-in tokens), kept on this machine only, readable only by this user."""

    def __init__(self, folder: Path):
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        self.cache: dict[str, dict] = {}

    def load(self, name: str) -> dict:
        if name not in self.cache:
            path = self.folder / f"{name}.json"
            self.cache[name] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        return self.cache[name]

    def save(self, name: str) -> None:
        path = self.folder / f"{name}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cache.get(name, {}), indent=1), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(path)


def run_once(hub: Hub, name: str, states: StateFile, force: bool = False) -> None:
    for c in hub.config(name):
        cname, ctype = c["name"], c["type"]
        fn = CONNECTORS.get(ctype)
        state = states.load(cname)
        state["_collector"] = name
        meta = state.setdefault("_run", {})
        waiting = meta.get("waiting_sign_in")
        due = force or waiting or c.get("run_now") or time.time() - meta.get("last", 0) >= c["interval_minutes"] * 60
        if not fn or not due:
            continue
        ctx = Context(cname, c["settings"], c.get("secrets") or {}, state, hub.send,
                      lambda msg, n=cname: log.info("%s: %s", n, msg))
        ctx.code_repos = c.get("code_repos") or []
        # repositories chosen on the Admin page; None from an older hub, which means no choosing (collect everything)
        ctx.selected_repos = c.get("selected_repos")
        ctx.note = ""  # a connector's remark for the Admin page, e.g. that repositories need choosing
        started = time.time()
        try:
            fn(ctx)
            ctx.flush()
            meta.update(last=started, waiting_sign_in=False)
            msg = f"sent {ctx.sent} item(s)" + (f", removed {ctx.deleted}" if ctx.deleted else "") + \
                f" in {time.time() - started:.0f}s" + (f" · {ctx.note}" if ctx.note else "")
            log.info("%s: %s", cname, msg)
            hub.status(cname, name, True, msg, ctx.sent)
        except NeedsSignIn as e:
            ctx.flush()
            meta["waiting_sign_in"] = True
            log.info("%s: waiting for sign-in: %s", cname, e)
            hub.status(cname, name, None, f"Waiting for sign-in: {e}", ctx.sent, e.prompt)
        except CollectError as e:
            _flush_quietly(ctx)
            meta.update(last=started, waiting_sign_in=False)
            log.warning("%s: %s", cname, e)
            hub.status(cname, name, False, str(e), ctx.sent)
        except Exception as e:
            _flush_quietly(ctx)
            meta.update(last=started, waiting_sign_in=False)
            log.error("%s failed:\n%s", cname, traceback.format_exc())
            hub.status(cname, name, False, f"{type(e).__name__}: {e}", ctx.sent)
        finally:
            states.save(cname)


def _flush_quietly(ctx: Context) -> None:
    try:
        ctx.flush()
    except CollectError:
        pass


def main(argv=None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["catalog"]:  # upload the catalog crawler's output (see collect/catalog.py)
        from .catalog import main as catalog_main
        sys.exit(catalog_main(args[1:]))
    p = argparse.ArgumentParser(prog="python -m notesearch.collect",
                                description="Pull work sources (Outlook, Teams, Zoom, Confluence, Azure DevOps, "
                                            "transcript folders) into NoteSearch.")
    p.add_argument("--hub", default=os.environ.get("HUB_URL", ""), help="hub URL, e.g. http://nas.local:8767")
    p.add_argument("--name", default=os.environ.get("COLLECTOR_NAME", ""), help="this collector's name, e.g. work-pc")
    p.add_argument("--token-file", default=os.environ.get("INGEST_TOKEN_FILE", ""),
                   help="file holding the ingest token (or set INGEST_TOKEN)")
    p.add_argument("--state-dir", default=os.environ.get("STATE_DIR", str(Path.home() / ".notesearch" / "state")))
    p.add_argument("--once", action="store_true", help="run every connector once and exit")
    p.add_argument("--check-every", type=int, default=60, help="seconds between checks for due connectors")
    a = p.parse_args(argv)
    from .. import logs
    logs.setup("collector", "%(asctime)s %(levelname)s %(message)s")
    token = os.environ.get("INGEST_TOKEN", "")
    if not token and a.token_file:
        token = Path(a.token_file).expanduser().read_text(encoding="utf-8").strip()
    if not a.hub or not a.name or not token:
        p.error("--hub, --name and an ingest token (--token-file or INGEST_TOKEN) are required")
    hub, states = Hub(a.hub, token), StateFile(Path(a.state_dir).expanduser())
    log.info("collector %s started (hub %s, state in %s)", a.name, a.hub, a.state_dir)
    while True:
        try:
            run_once(hub, a.name, states, force=a.once)
        except CollectError as e:
            log.warning("hub not reachable or refused: %s", e)
        if a.once:
            return
        time.sleep(a.check_every)


if __name__ == "__main__":
    sys.exit(main())
