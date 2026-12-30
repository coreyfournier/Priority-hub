"""The push agents and the collector package through MCP: Claude can read each agent's instructions and install or
update the collector on the user's work PC.

1. list_agents: every agent with its schedule, model and connector, and the package version.
2. get_agent: the full instructions and prompt, with the hub address and time zone filled in.
3. collector_download: a signed link to the zip (the same bytes as the Settings page's download), the zip's sha256,
   every file's sha256 and the steps; the link works without signing in, and not once altered or expired; no token
   in the package.
"""
import hashlib
import io
import os
import re
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
os.environ.update(HUB_PUBLISHED_DIR=str(ROOT / "pub"), MCP_TOKEN="m" * 40, ADMIN_TOKEN="a" * 40,
                  TZ="Europe/London", DATA_DIR=str(ROOT / "data"), PUBLISHED_DIR=str(ROOT / "published"))
os.environ.pop("HUB_URL", None)  # no hub: the server's own copy of the instructions

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from notesearch import server  # noqa: E402

checks = 0


def ok(cond, what, got=None):
    global checks
    assert cond, f"{what}: {got!r}"
    checks += 1


# 1. the agents
text = server.list_agents()
for agent in ("teams", "zoom", "artifacts"):
    ok(re.search(rf"^- {agent}: .*model sonnet", text, re.M), f"{agent} is listed with its model", text)
ok("teams: " in text and "Every 60m" in text and "Collector package version" in text, "schedule and package version", text)

# 2. one agent
t = server.get_agent("teams")
ok("## The prompt" in t and "{HUB_URL}" not in t and "{TIME_ZONE}" not in t and "http://nas.local:8767" in t
   and "Europe/London" in t, "the prompt with the hub address and time zone filled in", t[:300])
try:
    server.get_agent("nothing")
    ok(False, "an unknown agent is refused")
except ToolError:
    ok(True, "")

# 3. the package, through a signed link
from types import SimpleNamespace  # noqa: E402
from urllib.parse import parse_qs, urlparse  # noqa: E402

from notesearch import collector_package  # noqa: E402

ctx = SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(base_url="http://testserver/", scope={"notesearch.user": 1},
                                                                             url=SimpleNamespace(hostname="testserver"))))
text = server.collector_download(ctx)
link = re.search(r"^Link \(valid 10 minutes\): (\S+)", text, re.M).group(1)
zip_sha = re.search(r"^Zip sha256: ([0-9A-F]{64})", text, re.M).group(1)
rows = dict(re.findall(r"^- (\S+)  sha256 ([0-9a-f]{64})", text, re.M))
ok({"install-tasks.cmd", "update-prompts.cmd", "notesearch/collect/runner.py", "notesearch/collect/catalog.py",
    "notesearch/collect/TEAMS_AGENT.md", "notesearch/collect/install-tasks.ps1"} <= set(rows), "the files", sorted(rows))
ok("Get-FileHash" in text and "never ask them to paste it" in text, "the steps, and the token stays out", text[-800:])
web = TestClient(server.Auth(server.build_http_app(), "m" * 40, web_open=False, admin_token="a" * 40))
u = urlparse(link)
got = web.get(u.path, params={k: v[0] for k, v in parse_qs(u.query).items()})
ok(got.status_code == 200 and hashlib.sha256(got.content).hexdigest().upper() == zip_sha,
   "the link downloads without signing in, and the zip matches its sha256", got.status_code)
z = zipfile.ZipFile(io.BytesIO(got.content))
in_zip = {n[len("notesearch-collector/"):]: hashlib.sha256(z.read(n)).hexdigest() for n in z.namelist()}
ok(in_zip == rows, "the zip holds the files listed", set(in_zip) ^ set(rows))
page = TestClient(server.Auth(server.build_http_app(), "m" * 40, web_open=True, admin_token="a" * 40))
same = page.get("/api/v1/collector.zip", params={"hub": parse_qs(u.query)["hub"][0]}).content
ok(hashlib.sha256(same).hexdigest().upper() == zip_sha, "the Settings page's download is the same zip")
q = {k: v[0] for k, v in parse_qs(u.query).items()}
for what, bad in (("a changed signature", {**q, "sig": "0" * 64}), ("another hub", {**q, "hub": "http://evil.example.com"}),
                  ("no signature", {k: v for k, v in q.items() if k != "sig"}),
                  ("an expired link", collector_package.signed_query("a" * 40, q["hub"], q["tz"], now=1000.0))):
    ok(web.get(u.path, params=bad).status_code == 403, f"{what} is refused")
ok(web.get("/api/v1/collector.zip").status_code == 401, "the plain download still needs signing in")
ok("a" * 40 not in got.content.decode("latin-1"), "no token in the package")

print(f"agent tools: {checks} checks passed")
