"""Waking the GPU PC (wake-on-LAN), where background work falls back, and the job broker: queue, reasons a job
waits, cancel / clear / pause, other projects' jobs, and the admin routes."""
import tempfile
import threading
import time
from pathlib import Path

from starlette.testclient import TestClient

from notesearch.enrich import ollama as o
from notesearch.enrich import wake
from notesearch.enrich.api import build_app
from notesearch.enrich.db import EnrichDB

# ---------------------------------------------------------------- the packet and the settings
p = wake.magic_packet("00:11:22:AA:bb:cc")
assert p[:6] == b"\xff" * 6 and p[6:12] == bytes.fromhex("001122aabbcc") and len(p) == 102
assert wake.parse_mac("00-11-22-aa-bb-cc") == wake.parse_mac("001122aabbcc")
for bad in ("00:11:22:33:44", "zz:11:22:33:44:55", ""):
    try:
        wake.parse_mac(bad); raise SystemExit(f"accepted {bad!r}")
    except ValueError:
        pass

tmp = Path(tempfile.mkdtemp())
edb = EnrichDB(tmp / "enrich.db")
assert edb.wake_settings() == wake.DEFAULTS
for bad in ({"enabled": True}, {"broadcast": "nas.local"}, {"broadcast": "300.1.1.1"}, {"wait_seconds": 1},
            {"fallback": "anywhere"}, {"nope": 1}, {"port": True}):
    try:
        edb.update_wake_settings(bad); raise SystemExit(f"accepted {bad}")
    except ValueError:
        pass
s = edb.update_wake_settings({"enabled": True, "mac": "00-11-22-AA-BB-CC", "broadcast": "192.168.1.255",
                              "wait_seconds": 120})
assert s["mac"] == "00:11:22:aa:bb:cc" and edb.wake_settings()["wait_seconds"] == 120
print("packet and settings ok")

# ---------------------------------------------------------------- the waker's states
class Clock:
    t = 1000.0
    def __call__(self): return self.t

clock, sent, alive = Clock(), [], [False]


class Q:
    def alive(self): return alive[0]


events = wake.Events(clock=lambda: 0)
w = wake.Waker(edb.wake_settings, Q(), events, send=lambda *a: sent.append(a), clock=clock)
assert w.state() == "asleep"
assert w.hold() is True and len(sent) == 1 and sent[0] == ("00:11:22:aa:bb:cc", "192.168.1.255", 9)
assert w.state() == "waking"
clock.t += 30; assert w.hold() and len(sent) == 1          # within a minute: no resend
clock.t += 31; assert w.hold() and len(sent) == 2          # resent
alive[0] = True; clock.t += 10
assert w.hold() is False and w.state() == "awake" and w.last_wake_seconds == 71
assert "checked in 71 s" in events.list()[-1]["text"]
alive[0] = False
assert w.hold() is True                                    # asleep again: a new wake
clock.t += 121
assert w.hold() is False and w.state() == "no answer"      # gave up: work falls back
assert "falls back" in events.list()[-1]["text"]
clock.t += 300; assert w.hold() is False                   # still within retry_minutes (10)
clock.t += 301; assert w.hold() is True                    # tries again
edb.update_wake_settings({"enabled": False})
assert w.state() == "off" and w.hold() is False
assert w.wake_now() is None and "System page" in events.list()[-1]["text"]   # the button works while off
w2 = wake.Waker(edb.wake_settings, Q(), events, send=lambda *a: (_ for _ in ()).throw(OSError("no route")),
                clock=clock)
edb.update_wake_settings({"enabled": True})
assert w2.hold() is False and "no route" in w2.last_error  # can't send: don't hold work
print("waker states ok")

# ---------------------------------------------------------------- where background work falls back
class E:
    def __init__(self, name, kind): self.name, self.kind = name, kind

eps = [E("gpu", "agent"), E("nas", "ollama"), E("cloud", "openai")]
assert [e.name for e in o.route(eps, "nas")] == ["gpu", "nas"]
assert [e.name for e in o.route(eps, "nas_cloud")] == ["gpu", "nas", "cloud"]
assert [e.name for e in o.route(eps, "cloud")] == ["gpu", "cloud", "nas"]
assert [e.name for e in o.route(eps, "cloud_only")] == ["gpu", "cloud"], "cloud only: the NAS is never used"
assert [e.name for e in o.route(eps, None)] == ["gpu", "nas", "cloud"]
print("fallback routes ok")

# ---------------------------------------------------------------- the broker queue
q = o.AgentQueue(wake.Events())
results = {}


def submit(key, **kw):
    try:
        results[key] = q.run({"model": "qwen2.5:3b", "prompt": key}, 30, **kw)
    except Exception as e:
        results[key] = e


q.claim("pc", 0, {"version": "2", "models": [{"name": "qwen2.5:3b", "vram_mb": 2100}], "gpu": "Test GPU"})
threads = [threading.Thread(target=submit, args=(k,), kwargs=kw) for k, kw in
           (("a", {"purpose": "summaries"}), ("b", {"submitter": "other-project", "purpose": "tagging"}),
            ("c", {"purpose": "sensitivity"}))]
for t in threads:
    t.start(); time.sleep(0.05)
time.sleep(0.1)
jobs = q.list_jobs()
assert [j["position"] for j in jobs] == [0, 1, 2] and jobs[1]["submitter"] == "other-project", jobs
assert jobs[0]["blocked_by"].startswith("next") and jobs[2]["blocked_by"] == "behind 2 queued job(s)", jobs
job = q.claim("pc", 1)
assert job["prompt"] == "a"
jobs = q.list_jobs()
assert jobs[0]["state"] == "running" and jobs[0]["agent"] == "pc"
assert jobs[1]["blocked_by"] == "next; waiting for the 1 running job(s) to finish", jobs[1]
q.pause(True)
assert q.list_jobs()[1]["blocked_by"] == "the queue is paused" and q.claim("pc", 0.2) is None
assert q.complete("pc", job["id"], "answer a", None)
q.pause(False)
b_id = next(j["id"] for j in q.list_jobs() if j["submitter"] == "other-project")
assert q.cancel(b_id) and not q.cancel(b_id)
c = q.claim("pc", 1)
assert c["prompt"] == "c"
assert q.cancel(c["id"])                                   # running: its answer is thrown away
assert q.complete("pc", c["id"], "late", None) is False
for t in threads:
    t.join(10)
assert results["a"] == "answer a", results
assert isinstance(results["b"], o.Unreachable) and "cancelled" in str(results["b"])
assert isinstance(results["c"], o.Unreachable)
d = q.describe()
assert d["completed_jobs"] == 1 and d["cancelled_jobs"] == 2 and d["pending_jobs"] == 0
assert d["agent_details"]["pc"]["gpu"] == "Test GPU" and d["agent_details"]["pc"]["today"]["jobs"] == 1

# clear removes queued jobs only
results.clear()
threads = [threading.Thread(target=submit, args=(k,), kwargs={"submitter": s}) for k, s in
           (("x", "enricher"), ("y", "other-project"), ("z", "other-project"))]
for t in threads:
    t.start()
time.sleep(0.2)
assert q.clear("other-project") == 2 and len(q.list_jobs()) == 1
assert q.clear() == 1
for t in threads:
    t.join(10)
assert all(isinstance(v, o.Unreachable) for v in results.values()), results

# a paused queue makes the enricher's agent endpoint unavailable, so its work falls back
ep = o.AgentEndpoint("gpu", q)
assert ep.check()
q.pause(True); assert not ep.check() and "paused" in ep.last_error; q.pause(False)

# no agent: reasons come from the waker
q2 = o.AgentQueue()
q2.waker = type("W", (), {"state": lambda self: "waking"})()
def held():
    try:
        q2.run({"model": "m"}, 6, hold=lambda: True)
    except o.Unreachable:
        pass


t = threading.Thread(target=held); t.start(); time.sleep(0.1)
assert q2.list_jobs()[0]["blocked_by"] == "the GPU PC is waking up"
q2.clear(); t.join(10)

# a job lost on its way to the agent (the connection broke) goes back to the front when the agent asks again,
# instead of holding the queue up until it times out
q3 = o.AgentQueue(wake.Events())
got = {}


def ask(key):
    try:
        got[key] = q3.run({"model": "m", "prompt": key}, 30)
    except Exception as e:
        got[key] = e


def wait_for(cond):
    end = time.monotonic() + 5
    while not cond():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


first = threading.Thread(target=ask, args=("first",)); first.start(); wait_for(lambda: len(q3.pending) == 1)
second = threading.Thread(target=ask, args=("second",)); second.start(); wait_for(lambda: len(q3.pending) == 2)
lost = q3.claim("pc", 0)
assert lost["prompt"] == "first"
again = q3.claim("pc", 1)
assert again["id"] == lost["id"] and len(q3.pending) == 1, "the lost job comes first"
assert q3.claim("laptop", 0)["prompt"] == "second", "another agent's asking takes nothing back"
assert len(q3.pending) == 0 and q3.describe()["running_jobs"] == 2
assert q3.complete("pc", again["id"], "one", None)
assert "lost a m job" in str(q3.events.list() if hasattr(q3.events, "list") else vars(q3.events))
# its answer may still arrive after it was taken back: used, and not run twice
q3._take_back("laptop")
late = q3.pending[0].id
assert q3.complete("laptop", late, "two", None) and not q3.pending
first.join(10); second.join(10)
assert got == {"first": "one", "second": "two"}, got

# a claim whose connection broke stops waiting once the agent asks again, so it can't swallow the next job
stale = []
old = threading.Thread(target=lambda: stale.append(q3.claim("pc", 20))); old.start()
wait_for(lambda: q3.polls["pc"] == 3)
fresh = []
new = threading.Thread(target=lambda: fresh.append(q3.claim("pc", 20))); new.start()
old.join(5)
assert stale == [None], "the older claim ends at once, empty"
third = threading.Thread(target=ask, args=("third",)); third.start(); new.join(5)
assert fresh[0]["prompt"] == "third"

# lost every time (the PC crashes on it?): it fails instead of going round for ever
assert q3.claim("pc", 0)["id"] == fresh[0]["id"] and q3.claim("pc", 0)["id"] == fresh[0]["id"]
assert q3.claim("pc", 0) is None
third.join(10)
assert isinstance(got["third"], o.OllamaError) and "lost 3 times" in str(got["third"]), got["third"]
print("broker queue ok")

# ---------------------------------------------------------------- the admin and broker routes
pool = o.Ollama([{"name": "gpu-agent", "type": "agent"}])
pool.waker = wake.Waker(edb.wake_settings, pool.queue, pool.events, send=lambda *a: sent.append(a))


class Wk:
    def set(self): pass


class Worker:
    ollama = pool
    wake = Wk()
    status = {n: {} for n in __import__("notesearch.enrich.db", fromlist=["DEFAULTS"]).DEFAULTS}
    last_publish = None
    snapshot_id = None


T, AG, BR = "a" * 40, "g" * 40, "b" * 40
A = {"Authorization": f"Bearer {T}"}
c = TestClient(build_app(edb, Worker(), T, [], AG, None, BR))
r = c.get("/config/wake", headers=A).json()
assert r["settings"]["mac"] == "00:11:22:aa:bb:cc" and "nas" in r["fallbacks"]
assert c.patch("/config/wake", headers=A, json={"broadcast": "x"}).status_code == 400
assert c.patch("/config/wake", headers=A, json={"wait_seconds": 30}).json()["settings"]["wait_seconds"] == 30
n = len(sent)
assert c.post("/wake", headers=A).json() == {"sent": True} and len(sent) == n + 1
assert c.post("/wake", headers={"Authorization": f"Bearer {BR}"}).status_code == 401   # broker token: jobs only
assert c.get("/status", headers={"Authorization": f"Bearer {BR}"}).status_code == 401
assert c.post("/broker/pause", headers={"Authorization": f"Bearer {BR}"}, json={"paused": True}).status_code == 401


def fake_agent():
    hdr = {"Authorization": f"Bearer {AG}"}
    for _ in range(40):
        resp = c.post("/agent/claim", headers=hdr, json={"name": "pc", "info": {"version": "2", "gpu": "x" * 500}})
        if resp.status_code == 200:
            j = resp.json()
            c.post("/agent/result", headers=hdr, json={"name": "pc", "id": j["id"], "response": j["prompt"].upper()})
            return


pool.queue.claim("pc", 0)  # the agent is there
t = threading.Thread(target=fake_agent); t.start()
r = c.post("/broker/jobs", headers={"Authorization": f"Bearer {BR}"},
           json={"model": "qwen2.5:3b", "prompt": "hello", "submitter": "photo-tagger", "purpose": "captions"})
t.join(30)
assert r.status_code == 200 and r.json()["text"] == "HELLO", r.text
assert c.post("/broker/jobs", headers={"Authorization": f"Bearer {BR}"}, json={"model": "m"}).status_code == 400
assert c.get("/broker/jobs", headers={"Authorization": f"Bearer {BR}"}).json() == {"jobs": [], "paused": False}
st = c.get("/status", headers=A).json()
g = st["gpu"]
assert g["wake"]["state"] == "awake" and g["agent_details"]["pc"]["today"]["last"]["submitter"] == "photo-tagger"
assert len(g["agent_details"]["pc"]["gpu"]) == 120          # trimmed
assert c.post("/broker/pause", headers=A, json={"paused": True}).json() == {"paused": True}
assert c.get("/status", headers=A).json()["gpu"]["paused"] is True
assert c.post("/broker/pause", headers=A, json={"paused": "yes"}).status_code == 400
assert c.post("/broker/pause", headers=A, json={"paused": False}).status_code == 200
assert c.post("/broker/clear", headers=A, json={}).json() == {"cleared": 0}
assert c.delete("/broker/jobs/" + "0" * 32, headers=A).status_code == 404
print("routes ok")

# the web server forwards exactly these
from notesearch import web
allowed = lambda m, path: any(mm == m and rx.fullmatch(path) for mm, rx in web.ADMIN_ALLOWED)
assert allowed("GET", "config/wake") and allowed("PATCH", "config/wake") and allowed("POST", "wake")
assert allowed("GET", "broker/jobs") and allowed("DELETE", "broker/jobs/" + "a" * 32)
assert allowed("POST", "broker/clear") and allowed("POST", "broker/pause")
assert not allowed("POST", "broker/jobs") and not allowed("DELETE", "broker/jobs/x")
print("all good")

# ---------------------------------------------------------------- thinking models answer at once
class CaptureQueue:
    def run(self, payload, timeout, **kw): self.payload = payload; return " ok "
cq = CaptureQueue()
assert o.AgentEndpoint("gpu", cq).generate("qwen3.5:9b", "p", "", None, 100, 4096) == "ok"
assert cq.payload["think"] is False, "a thinking model would spend the answer budget thinking"
print("thinking off ok")

# ---------------------------------------------------------------- one context size for local models; long prompts cut
assert cq.payload["context"] == o.LOCAL_CONTEXT == 8192, "the endpoint's size, not the request's"
o.AgentEndpoint("gpu", cq, context=16384).generate("m", "p", "", None, 100, 4096)
assert cq.payload["context"] == 16384
long = "Note title: Plan\n\n" + "word " * 40000 + "\n\nSummarize this section in at most 80 words."
cut = o.fit(long, "system", 240, 8192)
assert len(cut) < len(long) and len(cut) <= (8192 - 240 - 256) * 3, len(cut)
assert cut.startswith("Note title: Plan") and cut.endswith("at most 80 words.") and "(cut to fit)" in cut
assert o.fit("short", "", 240, 8192) == "short"
print("context ok")
from notesearch.enrich import api as enrich_api
cur = [{"name": "gpu", "type": "agent", "context": 16384}]
assert enrich_api._validate_endpoints({"endpoints": [{"name": "gpu", "type": "agent"}]}, cur)[0]["context"] == 16384
for bad in (100, "8192", True, 10**7):
    try:
        enrich_api._validate_endpoints({"endpoints": [{"name": "gpu", "type": "agent", "context": bad}]}, cur)
        raise AssertionError(f"accepted {bad!r}")
    except ValueError:
        pass
print("context setting ok")
