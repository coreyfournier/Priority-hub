"""NoteSearch offload agent: takes AI jobs from the NAS enricher and runs them on a local Ollama (e.g. on a GPU).

The agent only makes outgoing connections: it long-polls the enricher's /agent/claim, runs the job on Ollama and posts
the answer to /agent/result. The machine it runs on needs no open port.

Environment:
  ENRICHER_URL  e.g. http://nas.local:8766
  AGENT_TOKEN   the enricher's AGENT_TOKEN (can only claim jobs and return results)
  AGENT_NAME    shown in the enricher's status (default: the host name)
  OLLAMA_URL    default http://ollama:11434
  STATE_DIR     optional: a folder shared with the PC (e.g. /state). The agent touches last-job in it at the start and
                end of every job, so the sleep-when-idle helper on the PC knows when it has been idle.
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
STATE_DIR = os.environ.get("STATE_DIR", "")
VERSION = "2"
MAX_BACKOFF = 30  # seconds: after the PC wakes, the agent is back within this
known_models: set[str] = set()
woke = False  # the PC slept since the last check-in (reported once, for the System page)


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


def mark_activity() -> None:
    """Tells the PC's sleep-when-idle helper that work is happening."""
    if not STATE_DIR:
        return
    try:
        path = os.path.join(STATE_DIR, "last-job")
        with open(path, "w") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%S"))
    except OSError as e:
        log(f"could not write {STATE_DIR}/last-job: {e}")


def gpu_name() -> str:
    try:
        with open("/proc/driver/nvidia/gpus/0000:01:00.0/information") as f:  # absent in most containers
            for line in f:
                if line.startswith("Model:"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return ""


def info() -> dict:
    """What the agent says about itself at each check-in: shown on the NAS's System page."""
    global woke
    out = {"version": VERSION, "woke": woke}
    woke = False
    try:
        _, ps = call(f"{OLLAMA}/api/ps", timeout=5)
        out["models"] = [{"name": m.get("name"), "vram_mb": round((m.get("size_vram") or 0) / 1048576)}
                         for m in (ps or {}).get("models", [])]
        _, ver = call(f"{OLLAMA}/api/version", timeout=5)
        out["ollama"] = (ver or {}).get("version", "")
    except Exception as e:
        out["ollama"] = f"not reachable ({type(e).__name__})"
    if g := gpu_name():
        out["gpu"] = g
    return out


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
    if "think" in job:  # False: a thinking model answers at once instead of spending the answer budget thinking
        body["think"] = job["think"]
    if job.get("images"):
        body["images"] = job["images"]
    _, res = call(f"{OLLAMA}/api/generate", body, timeout=900)
    return (res.get("response") or "").strip()


def main() -> None:
    global woke
    log(f"agent {NAME}: taking jobs from {ENRICHER}, running them on {OLLAMA}")
    backoff = 5
    wall, mono = time.time(), time.monotonic()
    while True:
        # the monotonic clock stops while the PC sleeps and the wall clock doesn't: a gap means it slept
        slept = (time.time() - wall) - (time.monotonic() - mono)
        if slept > 60:
            log(f"the PC was asleep for about {max(1, round(slept / 60))} min")
            woke, backoff = True, 5
        wall, mono = time.time(), time.monotonic()
        try:
            status, job = enricher("/agent/claim", {"info": info()}, timeout=40)
            backoff = 5
            if status == 204 or not job:
                continue
            mark_activity()
            started = time.monotonic()
            try:
                answer, error = run(job), None
            except Exception as e:  # report the failure; the enricher retries the item later
                answer, error = None, f"{type(e).__name__}: {e}"[:500]
            enricher("/agent/result", {"id": job["id"], "response": answer, "error": error}, timeout=30)
            mark_activity()
            log(f"job {job['id'][:8]} ({job['model']}) {'failed: ' + error if error else 'done'} "
                f"in {time.monotonic() - started:.1f}s")
        except urllib.error.HTTPError as e:
            if e.code == 401:
                log("the enricher rejected AGENT_TOKEN; check it matches the NAS")
            else:
                log(f"enricher returned HTTP {e.code}")
            time.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            log(f"enricher not reachable ({e}); retrying in {backoff}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
