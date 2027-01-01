"""Production deploys come from main: a checked, exported copy of it, never a working copy.

    python tools/deploy_guard.py check VERSION [--export DIR]
        Refuses unless the checkout is on main, has no changes (tracked or untracked), matches origin/main after a
        fetch, CI passed on that commit, and the tag vVERSION doesn't exist yet. With --export, writes that commit's
        files (git archive, so nothing that isn't committed) to DIR, which is what the deploy uploads and builds.
    python tools/deploy_guard.py tag VERSION
        After the deploy worked: tags the commit vVERSION and pushes the tag, so what's live can always be found.

CI is read from GitHub (check runs and commit statuses of the commit). The token comes from GITHUB_TOKEN, else from
git's credential helper; it is never printed. Exit code 0 means go, anything else means stop.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

BRANCH = "main"
OK_CONCLUSIONS = {"success", "skipped", "neutral"}
ROOT = Path(os.environ.get("DEPLOY_REPO") or Path(__file__).resolve().parent.parent)  # DEPLOY_REPO: another checkout


def git(*args: str, data: bytes | None = None) -> str:
    r = subprocess.run(["git", *args], cwd=ROOT, input=data, capture_output=True)
    if r.returncode:
        raise SystemExit(f"git {' '.join(args)} failed: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout.decode(errors="replace").strip()


def stop(why: str) -> None:
    raise SystemExit(f"NOT DEPLOYING: {why}")


def token() -> str:
    if os.environ.get("GITHUB_TOKEN"):
        return os.environ["GITHUB_TOKEN"]
    out = subprocess.run(["git", "credential", "fill"], cwd=ROOT, input=b"protocol=https\nhost=github.com\n\n",
                         capture_output=True).stdout.decode()
    m = re.search(r"^password=(.+)$", out, re.M)
    if not m:
        stop("no GitHub token (set GITHUB_TOKEN or sign git in to github.com) to read CI")
    return m.group(1).strip()


def repo_slug() -> str:
    url = git("remote", "get-url", "origin")
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(\.git)?$", url)
    if not m:
        stop(f"origin is not a GitHub repository: {url}")
    return m.group(1)


def github(path: str, tok: str) -> dict:
    req = urllib.request.Request(f"https://api.github.com/repos/{repo_slug()}/{path}",
                                 headers={"Authorization": f"token {tok}", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def ci_result(sha: str, tok: str) -> tuple[bool, str]:
    """(passed, what's wrong): every check run finished and passed (or was skipped), every status is success."""
    runs = github(f"commits/{sha}/check-runs?per_page=100", tok).get("check_runs", [])
    statuses = github(f"commits/{sha}/status", tok)
    if not runs and not statuses.get("statuses"):
        return False, "no CI has run on this commit yet"
    pending = [r["name"] for r in runs if r["status"] != "completed"]
    failed = [f"{r['name']} ({r['conclusion']})" for r in runs
              if r["status"] == "completed" and r["conclusion"] not in OK_CONCLUSIONS]
    failed += [f"{s['context']} ({s['state']})" for s in statuses.get("statuses", []) if s["state"] != "success"]
    if pending:
        return False, f"CI is still running: {', '.join(pending)}"
    if failed:
        return False, f"CI failed: {', '.join(failed)}"
    return True, f"{len(runs)} check(s) passed"


def check(version: str, export: str | None) -> None:
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        stop(f"the version is MAJOR.MINOR.PATCH, not {version!r}")
    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    if branch != BRANCH:
        stop(f"the checkout is on {branch}, not {BRANCH}")
    if git("status", "--porcelain"):
        stop("the checkout has uncommitted or untracked changes")
    git("fetch", "-q", "--tags", "origin", BRANCH)
    head, remote = git("rev-parse", "HEAD"), git("rev-parse", f"origin/{BRANCH}")
    if head != remote:
        stop(f"the checkout ({head[:7]}) is not origin/{BRANCH} ({remote[:7]}): pull or push first")
    if git("tag", "-l", f"v{version}"):
        stop(f"v{version} is already tagged (on {git('rev-list', '-n', '1', f'v{version}')[:7]}): pick the next version")
    passed, detail = ci_result(head, token())
    if not passed:
        stop(detail)
    print(f"ok: {BRANCH} at {head[:7]}, clean, matches origin, {detail}; v{version} is free")
    if export:
        out = Path(export)
        if out.exists():
            shutil.rmtree(out)
        out.mkdir(parents=True)
        archive = subprocess.run(["git", "archive", "--format=tar", head], cwd=ROOT, capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as t:
            t.extractall(out, filter="data")
        print(f"exported {head[:7]} to {out}")


def tag(version: str) -> None:
    head = git("rev-parse", "HEAD")
    if git("rev-parse", "--abbrev-ref", "HEAD") != BRANCH or head != git("rev-parse", f"origin/{BRANCH}"):
        stop(f"tag from the {BRANCH} commit that was deployed")
    git("tag", "-a", f"v{version}", "-m", f"deployed {version}", head)
    git("push", "-q", "origin", f"v{version}")
    print(f"tagged {head[:7]} v{version} and pushed the tag")


def main(argv: list[str]) -> None:
    if len(argv) < 2 or argv[0] not in ("check", "tag"):
        raise SystemExit(__doc__)
    if argv[0] == "check":
        export = argv[argv.index("--export") + 1] if "--export" in argv else None
        check(argv[1], export)
    else:
        tag(argv[1])


if __name__ == "__main__":
    main(sys.argv[1:])
