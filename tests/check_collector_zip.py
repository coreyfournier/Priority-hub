"""The collector download: everything install-tasks.ps1 needs, for the address the other computer uses; and, on Windows,
refreshing the prompts of agents already set up changes only those (no scheduled task is touched here)."""
import io
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

os.environ["TZ"] = "Europe/London"
from starlette.requests import Request  # noqa: E402

root = Path(tempfile.mkdtemp())
for k in ("DATA_DIR", "PUBLISHED_DIR", "LOCAL_DIR", "NOTES_DIR", "HUB_DIR"):
    os.environ[k] = str(root / k.lower())
from notesearch import web  # noqa: E402


def download(query="", host="nas.local:8765"):
    r = web._collector_zip(Request({"type": "http", "method": "GET", "path": "/", "query_string": query.encode(), "scheme": "http",
                                    "server": ("nas.local", 8765), "headers": [(b"host", host.encode())]}))
    return zipfile.ZipFile(io.BytesIO(r.body))


z = download("hub=https%3A%2F%2Fhub.example.com%3A8767%2F")
names = {n.removeprefix("notesearch-collector/") for n in z.namelist()}
assert {"install-tasks.cmd", "update-prompts.cmd", "run-collector.cmd", "notesearch/collect/install-tasks.ps1",
        "notesearch/collect/TEAMS_AGENT.md", "TEAMS_AGENT.md"} <= names, names
read = lambda z, n: z.read("notesearch-collector/" + n).decode()
cmd = read(z, "update-prompts.cmd")
assert "-Hub https://hub.example.com:8767 -TimeZone Europe/London -PromptsOnly" in cmd and r"notesearch\collect\install-tasks.ps1" in cmd, cmd
assert "-PromptsOnly" not in read(z, "install-tasks.cmd") and "--hub https://hub.example.com:8767 " in read(z, "run-collector.cmd")
# the agents' tasks start with no window at all (conhost --headless), so a new package keeps that
assert '-Execute "conhost.exe"' in read(z, "notesearch/collect/install-tasks.ps1") \
    and "--headless powershell.exe" in read(z, "notesearch/collect/install-tasks.ps1")
for bad in ("", "hub=x%26calc", "hub=http%3A%2F%2Fa%20%26%20calc", "hub=http%3A%2F%2Fa%22%0D%0Acalc"):
    c = read(download(bad), "install-tasks.cmd")
    assert "-Hub http://nas.local:8767 " in c and "calc" not in c, (bad, c)

# the download runs on its own: unzipped, the collector and every connector import with nothing else of notesearch
alone = root / "alone"
z.extractall(alone)
r = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                    "import notesearch.collect.runner, notesearch.collect.folder; from notesearch import logs; "
                    "print(notesearch.__file__)", str(alone / "notesearch-collector")], capture_output=True, text=True, timeout=60)
assert r.returncode == 0 and str(alone) in r.stdout, "the collector can't start from the download: " + r.stderr[-800:]

# the package knows its version, and the collector installed from it reports that version
from notesearch import collector_package  # noqa: E402
current = collector_package.current_version()
assert read(z, "PACKAGE_VERSION").strip() == current, "the zip carries the package's version"
assert read(download("hub=http%3A%2F%2Fother.example%3A8767"), "PACKAGE_VERSION").strip() == current, \
    "the version doesn't depend on the hub address in the starter scripts"
r = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                    "from notesearch.collect import runner; print(runner.package_version())",
                    str(alone / "notesearch-collector")], capture_output=True, text=True, timeout=60)
assert r.stdout.strip() == current, ("an installed collector reports its package's version", r.stdout, r.stderr[-400:])

ps = shutil.which("powershell") if os.name == "nt" else None
if ps:
    z.extractall(root)
    home = root / "home"
    agents = home / ".notesearch" / "agents"
    agents.mkdir(parents=True)
    (agents / "teams.md").write_text("old prompt")
    (agents / "run-teams.ps1").write_text("& claude -p --allowedTools 'mcp__m365' 2>&1")
    r = subprocess.run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(root / "notesearch-collector/notesearch/collect/install-tasks.ps1"),
                        "-Hub", "http://nas.local:8767", "-TimeZone", "Europe/London", "-PromptsOnly"],
                       env={**os.environ, "USERPROFILE": str(home)}, capture_output=True, text=True, timeout=90)
    new = (agents / "teams.md").read_text(encoding="utf-8")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "http://nas.local:8767" in new and "{HUB_URL}" not in new and "{TIME_ZONE}" not in new and len(new) > 1000, r.stdout + new[:200]
    assert (agents / "run-teams.ps1").read_text() == "& claude -p --allowedTools 'mcp__m365' 2>&1", "its tools and interval stay"
    assert sorted(p.name for p in agents.iterdir()) == ["run-teams.ps1", "teams.md", "teams.version"], "agents not set up here are left out"
    from notesearch.hub import agents as agent_docs  # noqa: E402
    from notesearch.collect.runner import prompt_versions  # noqa: E402
    want = {a["id"]: a["fingerprint"] for a in agent_docs.load()}
    assert (agents / "teams.version").read_text(encoding="utf-8") == want["teams"], \
        ("PowerShell's fingerprint of the prompt matches the hub's", (agents / "teams.version").read_text(), want["teams"])
    assert prompt_versions(agents) == f"teams={want['teams']}", prompt_versions(agents)
    (agents / "zoom.md").write_text("installed before fingerprints were saved")
    assert prompt_versions(agents) == f"teams={want['teams']},zoom=unknown", prompt_versions(agents)
print("ALL COLLECTOR DOWNLOAD CHECKS PASSED" + ("" if ps else " (the script itself: only on Windows)"))
