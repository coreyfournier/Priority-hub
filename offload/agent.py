"""NoteSearch offload agent: takes AI jobs from the NAS enricher and runs them on a local Ollama (e.g. on a GPU).

The agent only makes outgoing connections: it long-polls the enricher's /agent/claim, runs the job on Ollama and posts
the answer to /agent/result. The machine it runs on needs no open port.

Environment:
  ENRICHER_URL  e.g. http://nas.local:8766
  AGENT_TOKEN   the enricher's AGENT_TOKEN (can only claim jobs and return results)
  AGENT_NAME    shown in the enricher's status (default: the host name)
  OLLAMA_URL    default http://ollama:11434
"""
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request

ENRICHER = os.environ["ENRICHER_URL"].rstrip("/")
TOKEN = os.environ["AGENT_TOKEN"]
NAME = os.environ.get("AGENT_NAME") or socket.gethostname()
OLLAMA = os.environ.get("OLLAMA_URL", "http://ollama:11434").rstrip("/")
known_models: set[str] = set()


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def call(url: str, body: dict | None = None, headers: dict | None = None, timeout: float = 60):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **(headers or {})},
                                 method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        return resp.status, (json.loads(raw) if raw else None)


def enricher(path: str, body: dict, timeout: float):
    return call(f"{ENRICHER}{path}", {"name": NAME, **body}, {"Authorization": f"Bearer {TOKEN}"}, timeout)


def ensure_model(model: str) -> None:
    if model in known_models:
        return
    _, tags = call(f"{OLLAMA}/api/tags", timeout=10)
    names = {m.get("name") for m in tags.get("models", [])} | {m.get("model") for m in tags.get("models", [])}
    if model not in names and f"{model}:latest" not in names:
        log(f"downloading {model}")
        _, res = call(f"{OLLAMA}/api/pull", {"model": model, "stream": False}, timeout=3600)
        if (res or {}).get("status") != "success":
            raise RuntimeError(f"pulling {model} failed: {res}")
    known_models.add(model)


def run(job: dict) -> str:
    ensure_model(job["model"])
    body = {"model": job["model"], "prompt": job["prompt"], "system": job.get("system", ""), "stream": False,
            "options": {"temperature": 0.2, "num_ctx": job.get("context", 4096),
                        "num_predict": job.get("max_tokens", 300), "repeat_penalty": 1.15}}
    if job.get("images"):
        body["images"] = job["images"]
    _, res = call(f"{OLLAMA}/api/generate", body, timeout=900)
    return (res.get("response") or "").strip()


def main() -> None:
    log(f"agent {NAME}: taking jobs from {ENRICHER}, running them on {OLLAMA}")
    backoff = 5
    while True:
        try:
            status, job = enricher("/agent/claim", {}, timeout=40)
            backoff = 5
            if status == 204 or not job:
                continue
            started = time.monotonic()
            try:
                answer, error = run(job), None
            except Exception as e:  # report the failure; the enricher retries the item later
                answer, error = None, f"{type(e).__name__}: {e}"[:500]
            enricher("/agent/result", {"id": job["id"], "response": answer, "error": error}, timeout=30)
            log(f"job {job['id'][:8]} ({job['model']}) {'failed: ' + error if error else 'done'} "
                f"in {time.monotonic() - started:.1f}s")
        except urllib.error.HTTPError as e:
            if e.code == 401:
                log("the enricher rejected AGENT_TOKEN; check it matches the NAS")
            else:
                log(f"enricher returned HTTP {e.code}")
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            log(f"enricher not reachable ({e}); retrying in {backoff}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
