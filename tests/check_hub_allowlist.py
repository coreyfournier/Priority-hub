"""Every call the web page makes to the hub (send/api with ${HUB}/...) is one the web server forwards (HUB_ALLOWED in
web.py); otherwise the page shows "... is not available here". Ids in the paths are filled in with sample values."""
import itertools
import re
from pathlib import Path

import notesearch
from notesearch.web import HUB_ALLOWED

js = (Path(notesearch.__file__).parent / "ui" / "app.js").read_text(encoding="utf-8")  # also inside the image
SAMPLES = ["2026-12-15", "0123456789ab", "n_0123456789ab", "tk_0123456789ab", "github", "1", "file.png"]

calls = set()
for m in re.finditer(r'send\("(GET|POST|PUT|PATCH|DELETE)",\s*`\$\{HUB\}/([^`?]*)', js):
    calls.add((m.group(1), m.group(2)))
for m in re.finditer(r'\bapi\(`\$\{HUB\}/([^`?]*)', js):
    calls.add(("GET", m.group(1)))

def allowed(method, path):
    return any(m == method and rx.fullmatch(path) for m, rx in HUB_ALLOWED)

missing = []
for method, path in sorted(calls):
    if "${" not in path:
        if not allowed(method, path):
            missing.append(f"{method} {path}")
        continue
    # a path with ids in it: allowed if some sample value for each id fits
    parts = re.split(r"\$\{[^}]*\}", path)

    if not any(allowed(method, "".join(p + (s[i] if i < len(s) else "") for i, p in enumerate(parts)))
               for s in itertools.product(SAMPLES, repeat=len(parts) - 1)):
        missing.append(f"{method} {path}")
assert len(calls) > 30, f"only {len(calls)} hub calls found in app.js: the pattern needs a look"
assert not missing, "the web server doesn't forward these hub calls (add them to HUB_ALLOWED in web.py):\n  " + "\n  ".join(missing)
print(f"ALL {len(calls)} HUB CALLS FROM THE PAGE ARE FORWARDED")

# the page's version: a fingerprint of its own files, served to open pages so they can offer a reload after a deploy
from notesearch import web  # noqa: E402
assert re.fullmatch(r"[0-9a-f]{12}", web.UI_VERSION) and web.ui_version() == web.UI_VERSION
api = next(r for r in web.routes() if isinstance(r, web.Mount) and r.path == "/api/v1")
assert any(getattr(r, "path", "") == "/version" for r in api.routes), "GET /api/v1/version"
print("the page's version is served")
