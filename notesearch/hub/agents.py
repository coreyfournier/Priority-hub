"""The push agents (Claude Code sessions that copy Zoom, Teams, artifacts ... into NoteSearch): their instructions, read
from the collector's *_AGENT.md files, for the Admin page to show and copy, and a combined prompt for one session.
"""
from __future__ import annotations

import re
from pathlib import Path

from ..collector_package import prompt_fingerprint

DOCS = Path(__file__).resolve().parent.parent / "collect"
LOOP = re.compile(r"^/loop (\d+)([mh]) <the prompt below>", re.M)


def _sections(text: str) -> dict[str, str]:
    out, current = {"intro": []}, "intro"
    for line in text.splitlines():
        if line.startswith("## "):
            current = line[3:].strip().lower()
            out[current] = []
        elif not line.startswith("# "):
            out[current].append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def _code_block(text: str) -> str:
    m = re.search(r"^```[^\n]*\n(.*?)^```", text, re.S | re.M)
    return m.group(1).rstrip() if m else ""


def load() -> list[dict]:
    """Every agent: id, title, intro, connector name, how often it runs, setup steps, the prompt, how to check it."""
    agents = []
    for path in sorted(DOCS.glob("*_AGENT.md")):
        text = path.read_text(encoding="utf-8")
        s = _sections(text)
        title = next((l[2:].strip() for l in text.splitlines() if l.startswith("# ")), path.stem)
        setup = s.get("one-time setup", "")
        conn = re.search(r"name `([a-z0-9][a-z0-9\-]*)`", setup)
        loop = LOOP.search(s.get("running it", ""))
        minutes = (int(loop.group(1)) * (60 if loop.group(2) == "h" else 1)) if loop else 60
        prompt = _code_block(s.get("the prompt", ""))
        model = re.search(r"^Model:\s*`?([\w.\-]+)`?", text, re.M)
        if not prompt:
            continue
        agents.append({"id": path.stem[:-6].lower(), "file": path.name, "title": title.split(":")[0].strip(),
                       "subtitle": title.split(":", 1)[1].strip() if ":" in title else "",
                       "intro": s.get("intro", ""), "connector": conn.group(1) if conn else None,
                       "every": f"{loop.group(1)}{loop.group(2)}" if loop else "1h", "minutes": minutes,
                       "model": model.group(1) if model else "sonnet",
                       "setup": setup, "running": s.get("running it", ""), "checking": s.get("checking it", ""),
                       "prompt": prompt, "fingerprint": prompt_fingerprint(prompt)})
    return agents


def combined(agents: list[dict]) -> dict:
    """One prompt that runs every agent in a single session, each no more often than its own schedule."""
    if not agents:
        return {"every": "1h", "prompt": ""}
    fastest = min(agents, key=lambda a: a["minutes"])
    parts = ["Run each of the NoteSearch agents below, one after the other. Finish one completely (including its own "
             "report) before starting the next, and never let a problem in one stop the others.\n"
             "Schedule: keep %USERPROFILE%\\.notesearch\\agents-last-run.json, shaped {\"<agent title>\": \"<ISO time>\"} "
             "(create it if missing). Skip an agent if less than its interval (in its heading) has passed since its "
             "time there; after running one, set its time to when it started. Agents not in the file always run.\n"
             "At the end, give one short line per agent: what it did, or that it was skipped until its next turn."]
    for i, a in enumerate(agents, 1):
        parts.append(f"===== Agent {i} of {len(agents)}: {a['title']} (every {a['every']}) =====\n{a['prompt']}")
    return {"every": fastest["every"], "prompt": "\n\n".join(parts)}
