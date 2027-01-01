"""The code sandbox: Ask's run_code tool runs a short Python script somewhere it can't reach anything.

Sandbox is the interface; EnricherSandbox is the implementation in use. The hub hands the script to the enricher
(POST /llm/run_code, with LLM_TOKEN), which queues it for the sandbox runner on the GPU machine (offload/runner). The
runner starts a new container for each script: no network, a read-only system, its memory, time and process count
capped, as a user with no rights, removed afterwards. Files the script saves in its folder come back (up to a size).

Nothing of the person's data goes with the script: only what the model wrote into it.
"""
from __future__ import annotations

import base64
from typing import Protocol

import httpx

from .. import users

MAX_CODE = 60_000  # characters: the runner passes the script as one argument
LIBRARIES = "qrcode, segno, Pillow, matplotlib, numpy, pandas, openpyxl, reportlab, python-docx"


class SandboxError(RuntimeError):
    """The sandbox couldn't run the script (no runner, a timeout on the way, a refusal)."""


class Sandbox(Protocol):
    def run(self, code: str, *, timeout: int, memory_mb: int, max_output_kb: int) -> dict:
        """{"exit_code", "stdout", "stderr", "timed_out", "seconds", "files": [{"name", "type", "size", "data"
        (bytes)}], "truncated"}; raises SandboxError."""
        ...

    def status(self) -> dict:
        """{"available": bool, "runners": [{"name", "seen_seconds_ago", "image_built", ...}]}"""
        ...


class EnricherSandbox:
    def __init__(self, url: str, token: str, user: int):
        self.url, self.token, self.user = url.rstrip("/"), token, user

    def _headers(self) -> dict:
        return users.headers(self.user, self.token)

    def run(self, code: str, *, timeout: int, memory_mb: int, max_output_kb: int) -> dict:
        code = str(code or "")
        if not code.strip():
            raise SandboxError("give the script to run")
        if len(code) > MAX_CODE:
            raise SandboxError(f"the script is too long (at most {MAX_CODE} characters)")
        body = {"code": code, "timeout": int(timeout), "memory_mb": int(memory_mb), "max_output_kb": int(max_output_kb)}
        try:
            r = httpx.post(f"{self.url}/llm/run_code", json=body, headers=self._headers(), timeout=timeout + 120,
                           trust_env=False)
        except httpx.HTTPError as e:
            raise SandboxError(f"the enricher couldn't be reached: {type(e).__name__}") from e
        if r.status_code != 200:
            try:
                msg = r.json().get("error") or r.text
            except ValueError:
                msg = r.text
            raise SandboxError(str(msg)[:400])
        out = r.json()
        files = []
        for f in out.get("files") or []:
            try:
                files.append({"name": str(f["name"]), "type": str(f.get("type") or ""), "size": int(f.get("size") or 0),
                              "data": base64.b64decode(f.get("data") or "")})
            except (KeyError, ValueError, TypeError):
                continue
        return {"exit_code": out.get("exit_code"), "stdout": str(out.get("stdout") or ""),
                "stderr": str(out.get("stderr") or ""), "timed_out": bool(out.get("timed_out")),
                "seconds": out.get("seconds"), "files": files, "truncated": bool(out.get("truncated"))}

    def status(self) -> dict:
        try:
            r = httpx.get(f"{self.url}/llm/sandbox", headers=self._headers(), timeout=10, trust_env=False)
            r.raise_for_status()
            return r.json()
        except (httpx.HTTPError, ValueError) as e:
            return {"available": False, "runners": [], "error": f"the enricher couldn't be reached: {type(e).__name__}"}
