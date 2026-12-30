"""Code sync for allowed repositories: download the branch as an archive, keep the text source files, upload them.

A repository is fetched again only when its branch's latest commit differs from the one indexed. Each sync uploads
every kept file; the hub skips unchanged files and removes files that no longer exist.
"""
import io
import os
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import PurePosixPath

from .base import USER_AGENT, CollectError

SKIP_DIRS = {".git", "node_modules", "vendor", "dist", "build", "out", "bin", "obj", "packages", "target",
             "__pycache__", ".venv", "venv", "coverage", ".next", ".nuxt", "bower_components", ".idea", ".vs",
             "Pods", ".gradle", "TestResults", "wwwroot/lib"}
SKIP_NAMES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "Cargo.lock", "composer.lock",
              "Gemfile.lock", "go.sum", "packages.lock.json"}
SKIP_SUFFIXES = (".min.js", ".min.css", ".map", ".lock", ".snap", ".designer.cs", ".g.cs", ".pb.go")
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".pdf", ".zip", ".gz", ".tgz", ".7z",
                   ".rar", ".jar", ".war", ".dll", ".exe", ".so", ".dylib", ".class", ".pyc", ".woff", ".woff2",
                   ".ttf", ".eot", ".otf", ".mp3", ".mp4", ".mov", ".avi", ".wav", ".psd", ".ai", ".sketch",
                   ".xlsx", ".xls", ".docx", ".doc", ".pptx", ".bin", ".dat", ".db", ".sqlite", ".nupkg", ".pfx",
                   ".p12", ".snk", ".keystore"}
LANGUAGES = {".py": "Python", ".js": "JavaScript", ".jsx": "JavaScript", ".mjs": "JavaScript", ".ts": "TypeScript",
             ".tsx": "TypeScript", ".cs": "C#", ".java": "Java", ".kt": "Kotlin", ".go": "Go", ".rb": "Ruby",
             ".php": "PHP", ".rs": "Rust", ".swift": "Swift", ".scala": "Scala", ".c": "C", ".h": "C", ".cpp": "C++",
             ".hpp": "C++", ".sql": "SQL", ".sh": "Shell", ".ps1": "PowerShell", ".psm1": "PowerShell",
             ".tf": "Terraform", ".bicep": "Bicep", ".yml": "YAML", ".yaml": "YAML", ".json": "JSON", ".xml": "XML",
             ".csproj": "XML", ".md": "Markdown", ".html": "HTML", ".css": "CSS", ".scss": "SCSS", ".vue": "Vue",
             ".proto": "Protobuf", ".graphql": "GraphQL", ".gradle": "Gradle", ".dart": "Dart"}
# never upload secrets that were committed by mistake
SECRET_NAMES = {".env", ".env.local", ".env.production", "id_rsa", "id_ed25519", "credentials.json",
                "secrets.json", "appsettings.secrets.json"}
SECRET_SUFFIXES = (".pem", ".key", ".pfx", ".p12")


def language(path: str) -> str:
    p = PurePosixPath(path)
    if p.name.lower() == "dockerfile":
        return "Dockerfile"
    return LANGUAGES.get(p.suffix.lower(), "")


def keep(path: str, size: int, max_bytes: int) -> bool:
    p = PurePosixPath(path)
    name = p.name
    low = name.lower()
    if size > max_bytes or size == 0:
        return False
    if any(part in SKIP_DIRS for part in p.parts[:-1]) or any(d in path for d in ("wwwroot/lib/",)):
        return False
    if name in SKIP_NAMES or low in SECRET_NAMES or low.endswith(SECRET_SUFFIXES) or low.endswith(SKIP_SUFFIXES):
        return False
    return p.suffix.lower() not in BINARY_SUFFIXES


def _text(data: bytes) -> str | None:
    if b"\x00" in data[:8000]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def download(url: str, headers: dict, max_bytes: int) -> str:
    """Stream an archive to a temporary file; returns its path. The caller deletes it."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers})
    fd, path = tempfile.mkstemp(prefix="ns-code-")
    size = 0
    try:
        with urllib.request.urlopen(req, timeout=300) as resp, os.fdopen(fd, "wb") as out:
            while chunk := resp.read(1 << 20):
                size += len(chunk)
                if size > max_bytes:
                    raise CollectError(f"archive is larger than {max_bytes // (1 << 20)} MB; skipped")
                out.write(chunk)
    except Exception:
        os.unlink(path)
        raise
    return path


def files_from_archive(path: str, max_file_bytes: int):
    """Yield (path, text) for kept files in a .tar.gz or .zip archive; strips the archive's top folder."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            names = [i for i in z.infolist() if not i.is_dir()]
            top = _common_top([i.filename for i in names])
            for info in names:
                rel = info.filename[len(top):].lstrip("/")
                if rel and keep(rel, info.file_size, max_file_bytes):
                    if (t := _text(z.read(info))) is not None:
                        yield rel, t
        return
    with tarfile.open(path, "r:*") as t:
        members = [m for m in t.getmembers() if m.isfile()]
        top = _common_top([m.name for m in members])
        for m in members:
            rel = m.name[len(top):].lstrip("/")
            if rel and keep(rel, m.size, max_file_bytes):
                f = t.extractfile(m)
                if f and (text := _text(f.read())) is not None:
                    yield rel, text


def _common_top(names: list[str]) -> str:
    """GitHub tarballs put everything under 'owner-repo-sha/'; strip such a single top folder."""
    tops = {n.lstrip("/").split("/", 1)[0] for n in names if "/" in n.lstrip("/")}
    if len(tops) == 1 and all("/" in n.lstrip("/") for n in names):
        return "/" + tops.pop() + "/" if names[0].startswith("/") else tops.pop() + "/"
    return "/" if names and names[0].startswith("/") else ""


def sync_repo(ctx, repo: dict, commit: str, archive_url: str, headers: dict) -> str:
    """Upload one repository's files at commit. Returns a short summary."""
    s = ctx.settings
    max_archive = int(s.get("max_archive_mb", 500)) << 20
    max_file = int(s.get("max_file_kb", 512)) << 10
    started = time.time()
    path = download(archive_url, headers, max_archive)
    try:
        sync = ctx.call("code/begin", {"connector": ctx.name, "key": repo["key"], "commit": commit})["sync"]
        batch, size, total = [], 0, 0
        for rel, text in files_from_archive(path, max_file):
            batch.append({"path": rel, "content": text, "language": language(rel)})
            size += len(text)
            if len(batch) >= 300 or size > 4_000_000:
                ctx.call("code/files", {"sync": sync, "files": batch})
                total += len(batch)
                batch, size = [], 0
        if batch:
            ctx.call("code/files", {"sync": sync, "files": batch})
            total += len(batch)
        r = ctx.call("code/end", {"sync": sync})
    finally:
        os.unlink(path)
    return f"{repo['full_name']}@{repo['branch']}: {total} files ({r.get('removed', 0)} removed) in {time.time() - started:.0f}s"


def sync_all(ctx, head_commit, archive_url) -> list[str]:
    """For each repository this connector should index: fetch it when its branch moved. Problems with one
    repository are reported on it and don't stop the others."""
    done = []
    for repo in getattr(ctx, "code_repos", []) or []:
        if not repo.get("branch"):
            continue
        try:
            commit = head_commit(repo)
            if commit and commit == repo.get("indexed_commit"):
                continue
            done.append(sync_repo(ctx, repo, commit, *archive_url(repo, commit)))
            ctx.log(done[-1])
        except CollectError as e:
            ctx.call("code/problem", {"connector": ctx.name, "key": repo["key"], "message": str(e)})
            ctx.log(f"code for {repo['full_name']}: {e}")
    return done


# ---------------------------------------------------------------- choosing repositories

def chosen(ctx) -> tuple[set[str] | None, bool]:
    """(keys of the repositories chosen on the Admin page, lowercased; whether any were chosen since the last run).
    None means an older hub that doesn't support choosing: collect from every repository."""
    selected = getattr(ctx, "selected_repos", None)
    if selected is None:
        return None, False
    keys = {k.lower() for k in selected}
    return keys, bool(keys - set(ctx.state.get("chosen_repos") or []))


def remember_chosen(ctx, keys: set[str] | None) -> None:
    """After a successful run: remember the choice, so a repository chosen later gets its history fetched."""
    if keys is not None:
        ctx.state["chosen_repos"] = sorted(keys)


def waiting_note(found: int | None) -> str:
    if found == 0:
        return "No repositories found: check the token's access and the org or project settings."
    what = f"{found} repositories found" if found is not None else "Repositories listed"
    return (f"{what}. Choose which to collect in Admin › Repositories; nothing from them is collected until you do.")
