"""The collector package for another computer (a work PC): the collector (notesearch/collect, standard library only),
the push agents' instructions (*_AGENT.md), the Task Scheduler installer and starter scripts pointing at this hub.

The same zip is the download on the Settings page (GET /api/v1/collector.zip) and the one Claude fetches through a
signed link (the MCP tool collector_download), so an agent can install or update it with one command and the bytes
never pass through its context. Its entries carry a fixed date, so the same files always make the same zip and its
sha256 can be checked. Paths are relative to the install folder. The ingest token is never part of it.

A signed link is /download/collector.zip?hub=&tz=&exp=&sig=: an HMAC (keyed from ADMIN_TOKEN) over the hub address,
time zone and expiry, so the read-only search server checks it without storing anything, and it stops working after
LINK_MINUTES.
"""
import hashlib
import hmac
import io
import re
import time
import zipfile
from pathlib import Path

PKG = Path(__file__).parent
INSTALL_DIR = r"%USERPROFILE%\.notesearch\collector"
LINK_MINUTES = 10
ZIP_DATE = (2020, 1, 1, 0, 0, 0)  # every entry's date: the same files make the same zip


def files(hub: str, tz: str) -> dict[str, bytes]:
    """path -> content."""
    tasks = ("@echo off\r\n%s\r\ncd /d %%~dp0\r\npowershell -NoProfile -ExecutionPolicy Bypass -File notesearch\\collect\\install-tasks.ps1 "
             f"-Hub {hub} -TimeZone {tz}%s %%*\r\npause\r\n")
    out: dict[str, bytes] = {"notesearch/__init__.py": b'"""NoteSearch (collector only)."""\n'}
    shared = set()
    for f in sorted((PKG / "collect").glob("*.py")):
        out[f"notesearch/collect/{f.name}"] = f.read_bytes()
        shared |= set(re.findall(r"^\s*from \.\. import ([\w, ]+)", f.read_text(encoding="utf-8"), re.M))
    for name in sorted({m.strip() for s in shared for m in s.split(",")}):  # notesearch modules the collector uses
        out[f"notesearch/{name}.py"] = (PKG / f"{name}.py").read_bytes()
    for f in sorted((PKG / "collect").glob("*.md")):
        out[f.name] = f.read_bytes()
        out[f"notesearch/collect/{f.name}"] = f.read_bytes()  # where install-tasks.ps1 looks
    out["notesearch/collect/install-tasks.ps1"] = (PKG / "collect" / "install-tasks.ps1").read_bytes()
    out["install-tasks.cmd"] = (tasks % (
        "REM Runs the collector and the push agents (Teams, Zoom, artifacts) from Windows Task Scheduler.\r\n"
        "REM For some agents only: install-tasks.cmd -Agents teams", "")).encode()
    out["update-prompts.cmd"] = (tasks % (
        "REM New prompts for the agents already set up on this computer; nothing else changes.", " -PromptsOnly")).encode()
    out["run-collector.cmd"] = (
        "@echo off\r\nREM NoteSearch collector. Put the token from Admin > Sources and connectors in\r\n"
        "REM %USERPROFILE%\\.notesearch\\token, then run this file (or schedule it at log on).\r\n"
        "cd /d %~dp0\r\n"
        "set PY=py\r\nwhere py >nul 2>nul || set PY=python\r\n"  # no py launcher: python on PATH
        f"%PY% -m notesearch.collect --hub {hub} --name work-pc --token-file "
        "%USERPROFILE%\\.notesearch\\token\r\n").encode()
    out["README.txt"] = (
        "NoteSearch collector\r\n====================\r\n"
        "Needs Python 3.10 or later (https://www.python.org/downloads/ or the Microsoft Store). Nothing else\r\n"
        "to install, except pywin32 for the Outlook desktop connector:  py -m pip install pywin32\r\n\r\n"
        "1. In NoteSearch, Admin > Sources and connectors > Set up a collector on another computer: copy the\r\n"
        "   token into %USERPROFILE%\\.notesearch\\token (a text file with only the token).\r\n"
        "2. Double-click run-collector.cmd. Leave it running; it checks every minute.\r\n"
        "3. Add connectors in Admin with \"runs on\" = work-pc.\r\n"
        "To run it and the push agents by themselves (Windows Task Scheduler): double-click install-tasks.cmd.\r\n"
        "Already set up, and the agents' instructions changed: double-click update-prompts.cmd.\r\n").encode()
    return out


def zip_bytes(hub: str, tz: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path, content in sorted(files(hub, tz).items()):
            info = zipfile.ZipInfo(f"notesearch-collector/{path}", date_time=ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, content)
    return buf.getvalue()


def _key(secret: str) -> bytes:
    return hmac.new(secret.encode(), b"priority-hub collector download", hashlib.sha256).digest()


def signature(secret: str, hub: str, tz: str, exp: int) -> str:
    return hmac.new(_key(secret), f"{hub}\n{tz}\n{exp}".encode(), hashlib.sha256).hexdigest()


def signed_query(secret: str, hub: str, tz: str, now: float | None = None) -> dict:
    exp = int((now or time.time()) + LINK_MINUTES * 60)
    return {"hub": hub, "tz": tz, "exp": str(exp), "sig": signature(secret, hub, tz, exp)}


def check(secret: str, params) -> tuple[str, str] | None:
    """(hub, tz) of a valid, unexpired signed link, else None."""
    hub, tz, exp, sig = (params.get(k) or "" for k in ("hub", "tz", "exp", "sig"))
    if not secret or not exp.isdigit() or int(exp) < time.time() or int(exp) > time.time() + LINK_MINUTES * 60 + 60:
        return None
    if not hmac.compare_digest(sig, signature(secret, hub, tz, int(exp))):
        return None
    return hub, tz


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def version(package: dict[str, bytes]) -> str:
    """One fingerprint for the whole package: it changes when any file does."""
    h = hashlib.sha256()
    for path in sorted(package):
        h.update(path.encode() + b"\0" + package[path] + b"\0")
    return h.hexdigest()[:12]


INSTALL_STEPS = f"""How to install or update (Windows, PowerShell; no administrator rights needed):
1. Use the folder the collector is already in; on a first install use {INSTALL_DIR}. Compare the file list with it:
   when every sha256 matches, it is up to date and nothing needs doing.
2. Download and check the zip, then unpack it over the folder (the link works for {LINK_MINUTES} minutes; ask for a new
   one after that):
   $zip = "$env:TEMP\\priority-hub-collector.zip"; Invoke-WebRequest -UseBasicParsing '<link>' -OutFile $zip
   (Get-FileHash $zip -Algorithm SHA256).Hash   # must equal the zip sha256 given
   Expand-Archive $zip "$env:TEMP\\priority-hub-collector" -Force
   Copy-Item "$env:TEMP\\priority-hub-collector\\notesearch-collector\\*" "<folder>" -Recurse -Force
3. First install only: the person puts their ingest token in %USERPROFILE%\\.notesearch\\token (Settings > Sources and
   connectors > Set up a collector; never ask them to paste it to you), then run install-tasks.cmd from the folder.
   It registers the collector and one Task Scheduler task per push agent (running `claude -p` with each prompt).
4. Already installed: when only *_AGENT.md files changed, run update-prompts.cmd (new prompts; tasks, intervals,
   models and allowed tools stay). When .py files changed, restart the collector:
   Stop-ScheduledTask -TaskName "Priority Hub collector"; Start-ScheduledTask -TaskName "Priority Hub collector"
   (or re-run install-tasks.cmd, which keeps each agent's model and allowed tools).
5. Check: Get-ScheduledTask -TaskName "Priority Hub*" lists the tasks; logs are in %USERPROFILE%\\.notesearch\\logs."""
