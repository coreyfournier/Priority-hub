"""NoteSearch sandbox runner: runs the hub's run_code scripts, each in a new locked-down container.

Like the GPU agent, it only makes outgoing connections: it long-polls the enricher's /agent/sandbox/claim (AGENT_TOKEN)
and posts the result to /agent/sandbox/result. It never takes AI jobs, and the GPU agent never takes these.

Each script gets its own container from the sandbox image (offload/sandbox):
- no network at all (network "none"), no access to the host or any folder of it;
- a read-only system; the script's folder (/work) and /tmp are small in-memory folders;
- its memory capped (no swap), one CPU, at most 128 processes, the job's time limit (killed after);
- running as nobody (65534), every capability dropped, no-new-privileges;
- removed afterwards, whatever happened.
The script goes in as an argument and the result comes back on the container's output: nothing is shared.

The runner builds the sandbox image itself (from /sandbox-src) when it is missing, and again every
SANDBOX_REBUILD_DAYS days without the cache and with the newest base image, so the system's security fixes come in
without a change in git. It talks to Docker through its socket, which makes it as powerful as Docker on this machine:
it only ever starts the sandbox image, with the limits above.

Environment:
  ENRICHER_URL          e.g. http://nas.local:8766
  AGENT_TOKEN           the enricher's AGENT_TOKEN
  AGENT_NAME            the runner reports as <AGENT_NAME>-sandbox
  SANDBOX_IMAGE         default notesearch-sandbox:local
  SANDBOX_REBUILD_DAYS  default 7
  SANDBOX_RUNTIME       optional: a stronger container runtime, e.g. runsc (gVisor) when it is installed
"""
import base64
import calendar
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request

import docker
import requests

ENRICHER = os.environ["ENRICHER_URL"].rstrip("/")
TOKEN = os.environ["AGENT_TOKEN"]
NAME = (os.environ.get("AGENT_NAME") or socket.gethostname()) + "-sandbox"
IMAGE = os.environ.get("SANDBOX_IMAGE", "notesearch-sandbox:local")
SOURCE = os.environ.get("SANDBOX_SOURCE", "/sandbox-src")
REBUILD_DAYS = float(os.environ.get("SANDBOX_REBUILD_DAYS", "7"))
RUNTIME = os.environ.get("SANDBOX_RUNTIME", "") or None
LABEL = "notesearch.sandbox"
VERSION = "1"
MAX_BACKOFF = 30
# the runner's own ceilings, whatever a job asks for
CAP = {"timeout": 300, "memory_mb": 4096, "max_output_kb": 20480}


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def call(path: str, body: dict, timeout: float):
    req = urllib.request.Request(f"{ENRICHER}{path}", data=json.dumps({"name": NAME, **body}).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        return resp.status, (json.loads(raw) if raw else None)


class Sandbox:
    def __init__(self):
        self.client = docker.from_env(timeout=1800)  # long enough for the image build's quiet steps
        self.built = 0.0  # when the image was built (seconds since 1970)

    def _image_time(self) -> float:
        try:
            img = self.client.images.get(IMAGE)
        except docker.errors.ImageNotFound:
            return 0.0
        created = img.attrs.get("Created", "")[:19]
        try:
            return float(calendar.timegm(time.strptime(created, "%Y-%m-%dT%H:%M:%S")))
        except ValueError:
            return 0.0

    def ensure_image(self) -> None:
        """Builds the image when it is missing or older than SANDBOX_REBUILD_DAYS."""
        self.built = self._image_time()
        age_days = (time.time() - self.built) / 86400
        if self.built and age_days < REBUILD_DAYS:
            return
        log("building the sandbox image" + (f" (it is {age_days:.0f} days old)" if self.built else ""))
        started = time.monotonic()
        self.client.images.build(path=SOURCE, tag=IMAGE, pull=True, nocache=True, rm=True, forcerm=True)
        self.built = self._image_time() or time.time()
        log(f"sandbox image built in {time.monotonic() - started:.0f}s")
        try:
            self.client.images.prune(filters={"dangling": True})
        except docker.errors.APIError:
            pass

    def clean(self) -> None:
        """Removes sandbox containers left behind (the runner stopped in the middle of a job)."""
        for c in self.client.containers.list(all=True, filters={"label": LABEL}):
            try:
                c.remove(force=True)
            except docker.errors.APIError:
                pass

    def info(self) -> dict:
        built = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.built)) if self.built else "not built"
        return {"version": VERSION, "engine": f"sandbox image built {built}, rebuilt every {REBUILD_DAYS:g} days"}

    def run(self, job: dict) -> dict:
        timeout = max(1, min(int(job["timeout"]), CAP["timeout"]))
        memory = max(64, min(int(job["memory_mb"]), CAP["memory_mb"]))
        max_output = max(16, min(int(job["max_output_kb"]), CAP["max_output_kb"]))
        arg = base64.b64encode(json.dumps({"code": job["code"], "timeout": timeout,
                                           "max_output_kb": max_output}).encode()).decode()
        c = self.client.containers.create(
            IMAGE, command=[arg], network_mode="none", mem_limit=f"{memory}m", memswap_limit=f"{memory}m",
            nano_cpus=1_000_000_000, pids_limit=128, read_only=True, user="65534:65534", working_dir="/work",
            tmpfs={"/work": f"rw,nosuid,nodev,size={max(64, max_output // 1024 * 2 + 32)}m,mode=1777",
                   "/tmp": "rw,nosuid,nodev,noexec,size=64m,mode=1777"},
            cap_drop=["ALL"], security_opt=["no-new-privileges"], ipc_mode="none", labels={LABEL: "1"},
            runtime=RUNTIME, detach=True)
        killed = False
        try:
            c.start()
            try:
                c.wait(timeout=timeout + 20)  # the script's limit is enforced inside; this is the backstop
            except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError):
                killed = True
                c.kill()
            out = c.logs(stdout=True, stderr=False).decode("utf-8", "replace").strip()
            err = c.logs(stdout=False, stderr=True).decode("utf-8", "replace").strip()
            c.reload()
            oom = bool(c.attrs.get("State", {}).get("OOMKilled"))
        finally:
            try:
                c.remove(force=True)
            except docker.errors.APIError:
                pass
        line = out.splitlines()[-1] if out else ""
        try:
            result = json.loads(line)
        except ValueError:
            why = "ran out of memory" if oom else "was stopped at the time limit" if killed else "failed"
            return {"exit_code": None, "timed_out": killed, "seconds": None, "stdout": "",
                    "stderr": f"the sandbox {why}. {err[-2000:]}".strip(), "files": [], "truncated": False}
        if oom:
            result["stderr"] = (result.get("stderr") or "") + "\n(the script ran out of memory)"
        return result


def main() -> None:
    log(f"sandbox runner {NAME}: taking code jobs from {ENRICHER}")
    sandbox = Sandbox()
    sandbox.clean()
    backoff = 5
    while True:
        try:
            sandbox.ensure_image()  # between jobs, so a weekly rebuild never interrupts one
        except Exception as e:  # Docker or the build failed: no jobs until it works (the NAS reports no runner)
            log(f"the sandbox image isn't ready: {type(e).__name__}: {e}")
            time.sleep(60)
            continue
        try:
            status, job = call("/agent/sandbox/claim", {"info": sandbox.info()}, timeout=40)
            backoff = 5
            if status == 204 or not job:
                continue
            started = time.monotonic()
            try:
                result, error = sandbox.run(job), None
            except Exception as e:  # Docker refused: report it, the hub shows the error
                result, error = None, f"{type(e).__name__}: {e}"[:500]
            call("/agent/sandbox/result", {"id": job["id"], "result": result, "error": error}, timeout=60)
            what = error or (f"exit {result.get('exit_code')}" + (", timed out" if result.get("timed_out") else "")
                             + f", {len(result.get('files') or [])} file(s)")
            log(f"job {job['id'][:8]} {what} in {time.monotonic() - started:.1f}s")
        except urllib.error.HTTPError as e:
            log("the enricher rejected AGENT_TOKEN; check it matches the NAS" if e.code == 401
                else f"enricher returned HTTP {e.code}")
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
