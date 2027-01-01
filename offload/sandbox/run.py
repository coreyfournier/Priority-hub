"""Runs inside the sandbox container: the one script it was given, then reports what happened as one JSON line.

The job comes as the first argument (base64 of JSON: code, timeout, max_output_kb). The script runs in /work (a small
in-memory folder) as its own process group; on time-out the whole group is killed. Whatever files it left in /work
come back, base64, while they fit max_output_kb. The script's own output is captured, so the only thing this
container prints is the report.
"""
import base64
import json
import mimetypes
import os
import signal
import subprocess
import sys
import time

WORK = os.environ.get("SANDBOX_WORK", "/work")  # the container's in-memory folder (another in tests)
MAX_TEXT = 20_000


def main() -> None:
    job = json.loads(base64.b64decode(sys.argv[1]))
    timeout, budget = int(job["timeout"]), int(job["max_output_kb"]) * 1024
    with open(os.path.join(WORK, "main.py"), "w", encoding="utf-8") as f:
        f.write(job["code"])
    started, timed_out = time.monotonic(), False
    p = subprocess.Popen([sys.executable, "main.py"], cwd=WORK, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        os.killpg(p.pid, signal.SIGKILL)
        out, err = p.communicate()
    seconds = round(time.monotonic() - started, 2)
    stdout = out.decode("utf-8", "replace")
    stderr = err.decode("utf-8", "replace")
    truncated = len(stdout) > MAX_TEXT or len(stderr) > MAX_TEXT
    used = len(stdout[-MAX_TEXT:].encode()) + len(stderr[-MAX_TEXT:].encode())
    files = []
    for name in sorted(os.listdir(WORK)):
        path = os.path.join(WORK, name)
        if name == "main.py" or not os.path.isfile(path) or os.path.islink(path):
            continue
        size = os.path.getsize(path)
        if used + size > budget or len(files) >= 20:
            truncated = True
            continue
        with open(path, "rb") as f:
            data = f.read()
        used += size
        files.append({"name": name[:100], "size": size, "data": base64.b64encode(data).decode(),
                      "type": mimetypes.guess_type(name)[0] or "application/octet-stream"})
    print(json.dumps({"exit_code": None if timed_out else p.returncode, "timed_out": timed_out, "seconds": seconds,
                      "stdout": stdout[-MAX_TEXT:], "stderr": stderr[-MAX_TEXT:], "files": files,
                      "truncated": truncated}))


if __name__ == "__main__":
    main()
