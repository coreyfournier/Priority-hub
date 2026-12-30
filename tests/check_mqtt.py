"""Home Assistant over MQTT (hub/mqtt.py), against an in-memory broker that keeps retained messages.

1. Settings: checked, per person, base topics never shared, the password only in the vault.
2. Publishing: discovery, status, counts and items; new, done, snoozed, raised and closed events from one comparison;
   no item text unless the person turns it on; nothing lost while the broker is down; stale items cleared.
3. Commands: off until turned on; only done, snooze, pin, unpin and details; only the person's own items; limited
   per hour; old ones ignored; in the change log as made by Home Assistant.
4. The hub's routes: read, save (with the password never sent back), and a refused base topic.
"""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
(ROOT / "vault.key").write_text("AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=\n")  # a test key
os.environ["VAULT_KEY_FILE"] = str(ROOT / "vault.key")

from starlette.testclient import TestClient  # noqa: E402

from notesearch.hub import mqtt  # noqa: E402
from notesearch.hub.app import Publisher, build_app  # noqa: E402
from notesearch.hub.events import Events  # noqa: E402
from notesearch.hub.notes import NoteStore  # noqa: E402
from notesearch.hub.store import HubDB  # noqa: E402
from notesearch.hub.tokens import Tokens  # noqa: E402

mqtt.SETTLE_SECONDS = 0.02
ADMIN = "a" * 40


def ok(cond, what):
    if not cond:
        print("FAILED:", what)
        sys.exit(1)
    print("ok:", what)


def wait(cond, secs=5.0):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


# ------------------------------------------------------------------ an in-memory broker


class Reason:
    def __init__(self, failure=False):
        self.is_failure = failure

    def __str__(self):
        return "Not authorized" if self.is_failure else "Success"


class Msg:
    def __init__(self, topic, payload, retain=False):
        self.topic, self.payload, self.retain = topic, payload, retain


def matches(pattern, topic):
    p, t = pattern.split("/"), topic.split("/")
    if p[-1] == "#":
        return t[:len(p) - 1] == p[:-1]
    return len(p) == len(t) and all(a in ("+", b) for a, b in zip(p, t))


class Broker:
    def __init__(self):
        self.retained, self.log, self.clients, self.up = {}, [], [], True
        self.passwords = {}
        self.lock = threading.RLock()

    def publish(self, topic, payload, retain):
        data = payload.encode() if isinstance(payload, str) else bytes(payload or b"")
        with self.lock:
            self.log.append((topic, data, retain))
            if retain:
                if data:
                    self.retained[topic] = data
                else:
                    self.retained.pop(topic, None)
            subs = [(c, s) for c in self.clients if c.connected for s in c.subs if matches(s, topic)]
        for c, _ in subs:
            c.on_message(c, None, Msg(topic, data, retain))

    def drop(self, client):
        """The connection breaks: the broker sends its last will."""
        client.connected = False
        if client.will:
            self.publish(*client.will)
        client.on_disconnect(client, None, None, Reason(True), None)

    def events(self, base):
        return [json.loads(p) for t, p, _ in self.log if t == f"{base}/focus/event"]

    def results(self, base):
        return [json.loads(p) for t, p, _ in self.log if t == f"{base}/focus/result"]


class Client:
    def __init__(self, broker, client_id):
        self.broker, self.id, self.subs, self.connected, self.will, self.creds = broker, client_id, [], False, None, None
        self.on_connect = self.on_disconnect = self.on_message = None
        broker.clients.append(self)

    def will_set(self, topic, payload, qos=0, retain=False):
        self.will = (topic, payload, retain)

    def username_pw_set(self, user, pw):
        self.creds = (user, pw)

    def tls_set(self):
        pass

    def reconnect_delay_set(self, **kw):
        pass

    def connect_async(self, host, port, keepalive=60):
        self.addr = (host, port)

    def loop_start(self):
        self.reconnect()

    def reconnect(self):
        good = self.broker.up and (not self.broker.passwords or self.broker.passwords.get((self.creds or ("", ""))[0]) == (self.creds or ("", ""))[1])
        self.connected = good
        self.on_connect(self, None, {}, Reason(not good), None)
        if good:
            for topic, data in list(self.broker.retained.items()):
                for s in self.subs:
                    if matches(s, topic):
                        self.on_message(self, None, Msg(topic, data, True))

    def subscribe(self, topic, qos=0):
        self.subs.append(topic)
        for t, data in list(self.broker.retained.items()):
            if matches(topic, t) and self.connected:
                self.on_message(self, None, Msg(t, data, True))

    def publish(self, topic, payload, qos=0, retain=False):
        if self.connected:
            self.broker.publish(topic, payload, retain)

        class Info:
            def wait_for_publish(self, timeout=None):
                return True
        return Info()

    def disconnect(self):
        self.connected = False

    def loop_stop(self):
        pass


# ------------------------------------------------------------------ people and their Focus


class Focus:
    """A person's Focus as the bridge sees it (Priorities.list and set_state)."""

    def __init__(self, items):
        self.items = {i["key"]: {"status": "open", "kind": "chat", "reasons": ["asked you directly"], **i} for i in items}
        self.calls = []

    def list(self, show="open"):
        return {"items": [dict(i) for i in self.items.values()
                          if show == "all" or i["status"] == show]}

    def set_state(self, key, changes, title=""):
        self.calls.append((key, changes))
        i = self.items[key]
        if changes.get("done"):
            i["status"] = "done"
        if changes.get("snoozed_until"):
            i["status"] = "snoozed"
        if "pinned" in changes:
            i["pinned"] = changes["pinned"]


db = HubDB(ROOT / "hub" / "hub.db")
db.rename_user(1, "Sam Rivera")
db.conn.execute("INSERT INTO users (id, name, is_admin, created) VALUES (2, 'Priya Shah', 0, ?)", (time.time(),))
db.conn.commit()
sam = Focus([{"key": "item:chat-1", "band": "P1", "title": "Budget numbers for Contoso"},
             {"key": "todo:n_1#2", "band": "P3", "title": "Send the retry design", "kind": "todo"}])
priya = Focus([{"key": "item:chat-9", "band": "P2", "title": "Priya's own item"}])
broker = Broker()
events, tokens = Events(), Tokens(db)
bridges = mqtt.Bridges(db, {1: sam, 2: priya}.get, tokens, events, client_factory=lambda cid: Client(broker, cid))

# ------------------------------------------------------------------ 1. settings

for bad, words in (({"host": "bad host!"}, "host name"), ({"port": 0}, "1-65535"), ({"base_topic": "a/#"}, "no + or #"),
                   ({"commands_per_hour": -1}, "0 to 1000"), ({"tls": "yes"}, "true or false")):
    try:
        mqtt.check_settings(bad)
        refused = ""
    except ValueError as e:
        refused = str(e)
    ok(words in refused, f"refused {bad}: {refused}")
try:
    db.update_settings({"mqtt_port": "1883"})
    generic = ""
except ValueError as e:
    generic = str(e)
ok("1-65535" in generic, "the general settings route checks MQTT settings too")
ok(mqtt.default_topic(1, "Sam Rivera") == "priorityhub/sam-rivera" and mqtt.default_topic(7, "") == "priorityhub/user7",
   "the default base topic is priorityhub/<name>")

# ------------------------------------------------------------------ 2. publishing

db.update_settings({"mqtt_host": "broker.local", "mqtt_port": 1883, "mqtt_tls": False, "mqtt_username": "ph-sam"}, 1)
db.secrets.put(1, "mqtt/password", "pw-sam")
broker.passwords = {"ph-sam": "pw-sam", "ph-priya": "pw-priya"}
bridges.reconcile()
SAM = "priorityhub/sam-rivera"
b1 = bridges.running[1][1]
ok(wait(lambda: broker.retained.get(f"{SAM}/status") == b"online"), "Sam's bridge connects and says online")
ok(b1.client.creds == ("ph-sam", "pw-sam"), "with the password from the vault")
ok(wait(lambda: f"{SAM}/focus/summary" in broker.retained), "and publishes the current state")
summary = json.loads(broker.retained[f"{SAM}/focus/summary"])
ok((summary["open"], summary["P1"], summary["P3"]) == (2, 1, 1), f"counts by band {summary}")
disc = {t: json.loads(p) for t, p in broker.retained.items() if t.startswith("homeassistant/")}
ok({t.split("/")[1] for t in disc} == {"binary_sensor", "sensor", "event"}
   and all("/priorityhub_sam-rivera/" not in t for t in disc) and all("/priorityhub_sam_rivera/" in t for t in disc),
   f"discovery for Home Assistant under its own node {sorted(disc)[:2]}")
ev = disc["homeassistant/event/priorityhub_sam_rivera/focus/config"]
ok(ev["event_types"] == mqtt.EVENT_TYPES and ev["state_topic"] == f"{SAM}/focus/event", "an event entity for Focus events")
items = {json.loads(p)["key"]: json.loads(p) for t, p in broker.retained.items() if t.startswith(f"{SAM}/focus/item/")}
ok(set(items) == {"item:chat-1", "todo:n_1#2"}, "each open item has its own retained topic")
everything = b"".join(p for _, p, _ in broker.log)
ok(b"Budget" not in everything and b"retry design" not in everything and b"asked you" not in everything,
   "no item text on MQTT unless the person turns it on")
ok(broker.events(SAM) == [], "the first look only records what is there: no events")

sam.items["item:chat-2"] = {"key": "item:chat-2", "band": "P2", "status": "open", "kind": "email", "title": "x", "reasons": []}
events.publish(1, "focus")
ok(wait(lambda: any(e["event_type"] == "new" for e in broker.events(SAM))), "a new item: a new event, from the live-update signal")
new = next(e for e in broker.events(SAM) if e["event_type"] == "new")
ok(new["key"] == "item:chat-2" and new["band"] == "P2" and new["kind_label"] == "email" and "title" not in new, f"{new}")
sam.items["item:chat-2"]["band"] = "P1"
sam.items["todo:n_1#2"]["status"] = "snoozed"
del sam.items["item:chat-1"]  # answered: it left Focus by itself
b1.poke()
ok(wait(lambda: {e["event_type"] for e in broker.events(SAM)} >= {"new", "raised", "snoozed", "closed"}),
   f"raised, snoozed and closed come from the same comparison {[e['event_type'] for e in broker.events(SAM)]}")
ok(wait(lambda: not any(t.endswith(mqtt.item_id("item:chat-1")) for t in broker.retained)), "a closed item's topic is cleared")
ok(json.loads(broker.retained[f"{SAM}/focus/summary"])["open"] == 1, "and the counts follow")

broker.drop(b1.client)
ok(broker.retained.get(f"{SAM}/status") == b"offline", "the broker says offline when the hub drops")
sam.items["item:chat-3"] = {"key": "item:chat-3", "band": "P1", "status": "open", "kind": "chat", "title": "y", "reasons": []}
b1.poke()
time.sleep(0.2)
ok(not any(e["key"] == "item:chat-3" for e in broker.events(SAM)), "while the broker is down nothing is sent")
broker.retained[f"{SAM}/focus/item/0000deadbeef"] = b'{"key":"old"}'  # left from before a restart
b1.client.reconnect()
ok(wait(lambda: any(e["key"] == "item:chat-3" and e["event_type"] == "new" for e in broker.events(SAM))),
   "after reconnecting, the new item's event goes out")
ok(wait(lambda: f"{SAM}/focus/item/0000deadbeef" not in broker.retained), "and a stale retained item is cleared")
ok(broker.retained.get(f"{SAM}/status") == b"online", "online again")

# ------------------------------------------------------------------ 3. commands

def command(base, **cmd):
    broker.publish(f"{base}/focus/command", json.dumps(cmd), False)


command(SAM, key="item:chat-2", action="done", request_id="r1")
ok(wait(lambda: any(r.get("request_id") == "r1" for r in broker.results(SAM))), "a command gets an answer")
r1 = next(r for r in broker.results(SAM) if r["request_id"] == "r1")
ok(not r1["ok"] and "turned off" in r1["error"] and sam.calls == [], f"commands are off until turned on: {r1['error']}")

db.update_settings({"mqtt_commands": True, "mqtt_commands_per_hour": 2}, 1)
bridges.reconcile()
b1 = bridges.running[1][1]
ok(wait(lambda: b1.connected), "a settings change restarts only that person's bridge")
command(SAM, key="item:chat-2", action="done", request_id="r2", sent=time.time())
ok(wait(lambda: any(r.get("request_id") == "r2" for r in broker.results(SAM))), "done")
ok(sam.calls[-1] == ("item:chat-2", {"done": True}) and sam.items["item:chat-2"]["status"] == "done", "the item is marked done")
ok(wait(lambda: any(e["event_type"] == "done" and e["key"] == "item:chat-2" for e in broker.events(SAM))), "and a done event follows")
log = tokens.changes(1)
ok(log and log[0]["via"] == "homeassistant" and log[0]["action"] == "focus.state" and log[0]["target"] == "item:chat-2",
   "the change log says Home Assistant made it")
for rid, cmd, words in (("r3", {"key": "item:chat-3", "action": "delete"}, "action must be one of"),
                        ("r4", {"key": "item:chat-9", "action": "done"}, "no open or snoozed"),  # Priya's item
                        ("r5", {"key": "item:chat-3", "action": "done", "sent": time.time() - 600}, "more than 5 minutes"),
                        ("r6", {"key": "item:chat-3", "action": "snooze", "until": time.time() + 400 * 86400}, "90 days")):
    command(SAM, request_id=rid, **cmd)
    ok(wait(lambda: any(r.get("request_id") == rid for r in broker.results(SAM))), f"{rid} answered")
    got = next(r for r in broker.results(SAM) if r["request_id"] == rid)
    ok(not got["ok"] and words in got["error"], f"refused: {got['error']}")
ok(priya.calls == [], "Sam's commands never reach Priya's items")
command(SAM, key="item:chat-3", action="snooze", request_id="r7", until="2099-01-01T00:00:00Z")
command(SAM, key="item:chat-3", action="pin", request_id="r8")
ok(wait(lambda: any(r.get("request_id") == "r8" for r in broker.results(SAM))), "more commands answered")
r7, r8 = (next(r for r in broker.results(SAM) if r["request_id"] == k) for k in ("r7", "r8"))
ok(not r7["ok"] and "90 days" in r7["error"], "a snooze far in the future is refused")
ok(r8["ok"], "pin works")
command(SAM, key="item:chat-3", action="unpin", request_id="r9")
ok(wait(lambda: any(r.get("request_id") == "r9" for r in broker.results(SAM))), "r9 answered")
r9 = next(r for r in broker.results(SAM) if r["request_id"] == "r9")
ok(not r9["ok"] and "limit set in Priority Hub (2 an hour)" in r9["error"], f"the hourly limit applies: {r9['error']}")
command(SAM, key="item:chat-3", action="details", request_id="r10")
ok(wait(lambda: any(r.get("request_id") == "r10" for r in broker.results(SAM))), "details answered")
r10 = next(r for r in broker.results(SAM) if r["request_id"] == "r10")
ok(r10["ok"] and r10["band"] == "P1" and "title" not in r10, "details without text when text is off")
db.update_settings({"mqtt_include_text": True}, 1)
bridges.reconcile()
b1 = bridges.running[1][1]
ok(wait(lambda: b1.connected), "reconnected")
command(SAM, key="item:chat-3", action="details", request_id="r11")
ok(wait(lambda: any(r.get("request_id") == "r11" for r in broker.results(SAM))), "details answered again")
r11 = next(r for r in broker.results(SAM) if r["request_id"] == "r11")
ok(r11["title"] == "y" and r11["why"] == [], "with text turned on, the title is included")

# ------------------------------------------------------------------ 4. two people, and the hub's routes

store = NoteStore(ROOT / "notes", None)
client = TestClient(build_app(db, store, Publisher(db, store, ROOT / "pub"), ADMIN, "i" * 40, events=events, mqtt=bridges))
priya_h = {"Authorization": f"Bearer {ADMIN}", "X-User-Id": "2"}
got = client.put("/mqtt", headers=priya_h, json={"host": "broker.local", "port": 1883, "tls": False,
                                                  "username": "ph-priya", "base_topic": SAM, "password": "pw-priya"})
ok(got.status_code == 400 and "used by another person" in got.json()["error"], "two people can't share a base topic")
got = client.put("/mqtt", headers=priya_h, json={"host": "broker.local", "port": 1883, "tls": False,
                                                  "username": "ph-priya", "password": "pw-priya"})
view = got.json()
ok(got.status_code == 200 and view["password_set"] and "pw-priya" not in got.text, "saved; the password is never sent back")
ok(view["default_topic"] == "priorityhub/priya-shah" and view["vault"]["unlocked"], "the view shows the default topic and the vault")
ok(wait(lambda: 2 in bridges.running and bridges.running[2][1].connected), "Priya's own bridge starts")
ok(wait(lambda: "priorityhub/priya-shah/focus/summary" in broker.retained), "publishing to her own topics")
ok(bridges.running[2][1].client.creds == ("ph-priya", "pw-priya"), "with her own password")
command("priorityhub/priya-shah", key="item:chat-3", action="done", request_id="p1")
ok(wait(lambda: any(r.get("request_id") == "p1" for r in broker.results("priorityhub/priya-shah"))), "answered")
ok(sam.items["item:chat-3"]["status"] == "open", "Priya's Home Assistant can't touch Sam's items")
ok(client.get("/mqtt", headers={**priya_h, "X-Written-By": "claude"}).status_code == 403, "not available to Claude")
ok(client.get("/mqtt", headers=priya_h).json()["status"]["state"] == "connected", "the status shows connected")
ok(client.post("/mqtt/test", headers=priya_h).json()["ok"], "the test message goes through")
broker.passwords["ph-priya"] = "changed"
ok("refused" in client.post("/mqtt/test", headers=priya_h).json()["error"], "a wrong password is reported by the test")
for b in list(bridges.running.values()):
    b[1].stop()
print("all good")
