"""Runs each check_*.py script in its own Python process.

The checks are plain scripts: they build what they need in a temporary folder, stand in for outside services with
small local HTTP servers, assert as they go, and exit non-zero on the first failure. Some replace library functions
while they run (for example the HTTP client a model call goes through), so each gets a fresh process.

Run: python -m pytest tests            (or run one directly: python tests/check_reports.py)
"""
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
CHECKS = sorted(p.name for p in TESTS.glob("check_*.py"))
END_TO_END = {"check_end_to_end.py", "check_end_to_end_enrich.py", "check_model_stamp.py", "check_threads.py"}  # these take a working folder as their argument


def _enricher_ready() -> str | None:
    """Why the enrichment end-to-end check can't run here, or None (it needs the enricher image's dependencies)."""
    missing = [m for m in ("spacy", "trafilatura", "pypdf") if importlib.util.find_spec(m) is None]
    if missing:
        return f"enricher dependencies not installed ({', '.join(missing)}): pip install -r requirements-enricher.txt"
    if not shutil.which("tesseract"):
        return "tesseract is not installed"
    return None


@pytest.mark.parametrize("script", CHECKS)
def test_check(script, tmp_path):
    if script == "check_end_to_end_enrich.py" and (why := _enricher_ready()):
        pytest.skip(why)
    args = [sys.executable, str(TESTS / script)] + ([str(tmp_path / "work")] if script in END_TO_END else [])
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}
    run = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", timeout=900)
    out = (run.stdout + run.stderr)[-6000:]
    assert run.returncode == 0, f"{script} failed (exit {run.returncode}):\n{out}"
