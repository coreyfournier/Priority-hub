"""Home Assistant over MQTT: each person's Focus changes published to their own broker, and commands back.

Each person who sets a broker in Settings gets a Bridge: its own connection, their password from the vault, their
base topic (priorityhub/<name> by default). It publishes, under that base topic:

  status                 online / offline (retained; the broker sends offline itself when the hub drops)
  focus/summary          open count and the count per band (retained)
  focus/event            new, done, snoozed, raised, closed (one message each; Home Assistant's event entity)
  focus/item/<id>        each open item (retained; cleared when it leaves Focus)
  focus/result           the answer to a command
and Home Assistant's discovery configs under homeassistant/<component>/<node>/..., and it reads focus/command:
  {"key", "action": done|snooze|pin|unpin|details, "until"?, "request_id"?, "sent"?}

What changed is found by comparing the person's Focus list with what was last published: after every Focus change
(the hub's live-update signal), every 5 minutes, and after reconnecting (so nothing is lost while the broker is
down). Item text (titles, why an item ranks there) is sent only when the person turns it on. Commands are off until
the person turns them on, are limited per hour, act only on that person's items, and are in the change log as made
by Home Assistant.
"""
from __future__ import annotations

import hashlib
import json
import logging
import queue
import re
import threading
import time
from datetime import datetime, timezone

log = logging.getLogger(__name__)

EVENT_TYPES = ["new", "done", "snoozed", "raised", "closed"]
ACTIONS = ("done", "snooze", "pin", "unpin", "details")
BANDS = ("P1", "P2", "P3", "P4")
KIND_LABELS = {"chat": "Teams chat", "email": "email", "todo": "to-do", "ns_todo": "to-do", "next_step": "next step",
               "report": "report", "ticket": "ticket", "my_pr": "your pull request", "review_reply": "PR comment"}
RECHECK_SECONDS = 300
SETTLE_SECONDS = 1.5
STALE_COMMAND_SECONDS = 300
MAX_SNOOZE_DAYS = 90
TOPIC_RE = re.compile(r"[A-Za-z0-9_\-]+(/[A-Za-z0-9_\-]+){0,4}")


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:40]


def default_topic(user: int, name: str) -> str:
    return f"priorityhub/{slug(name) or f'user{user}'}"


def node_id(base: str) -> str:
    """The base topic as Home Assistant's discovery node id (priorityhub/sam -> priorityhub_sam)."""
    return re.sub(r"[^A-Za-z0-9_]", "_", base)


def item_id(key: str) -> str:
    """A Focus key as one topic level (keys hold ':' and '/'); the key itself is in the message."""
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else None


def check_settings(body: dict) -> dict:
    """The MQTT settings a person saves, checked. Raises ValueError."""
    out = {}
    host = body.get("host", "")
    if not isinstance(host, str) or (host and not re.fullmatch(r"[A-Za-z0-9.\-]{1,253}", host.strip())):
        raise ValueError("the broker address must be a host name or IP address, such as homeassistant.local")
    out["mqtt_host"] = host.strip()
    port = body.get("port", 8883)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError("the port must be 1-65535")
    out["mqtt_port"] = port
    user = body.get("username", "")
    if not isinstance(user, str) or len(user) > 100 or any(c in user for c in "\r\n"):
        raise ValueError("the username must be at most 100 characters")
    out["mqtt_username"] = user.strip()
    topic = body.get("base_topic", "")
    if not isinstance(topic, str) or (topic.strip() and not TOPIC_RE.fullmatch(topic.strip().strip("/"))):
        raise ValueError("the base topic is letters, digits, - and _, in up to 5 levels split by /, "
                         "such as priorityhub/sam (no + or #)")
    out["mqtt_base_topic"] = topic.strip().strip("/")
    for key, name in (("tls", "mqtt_tls"), ("include_text", "mqtt_include_text"), ("commands", "mqtt_commands")):
        v = body.get(key, key == "tls")
        if not isinstance(v, bool):
            raise ValueError(f"{key} must be true or false")
        out[name] = v
    per_hour = body.get("commands_per_hour", 30)
    if not isinstance(per_hour, int) or isinstance(per_hour, bool) or not 0 <= per_hour <= 1000:
        raise ValueError("Home Assistant changes an hour must be a whole number from 0 to 1000")
    out["mqtt_commands_per_hour"] = per_hour
    return out


SETTING_OF = {"host": "mqtt_host", "port": "mqtt_port", "tls": "mqtt_tls", "username": "mqtt_username",
              "base_topic": "mqtt_base_topic", "include_text": "mqtt_include_text", "commands": "mqtt_commands",
              "commands_per_hour": "mqtt_commands_per_hour"}


def check_one(setting: str, value):
    """One MQTT setting (mqtt_host, ...) checked as check_settings checks it. Raises ValueError."""
    field = next(k for k, v in SETTING_OF.items() if v == setting)
    return check_settings({field: value})[setting]


def paho_client(client_id: str):
    import paho.mqtt.client as mqtt
    return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, clean_session=True)


class Bridge:
    """One person's connection to their broker."""

    def __init__(self, user: int, cfg: dict, priorities, on_change=None, log_change=None, client_factory=paho_client,
                 clock=time.time):
        self.user, self.cfg, self.p = user, cfg, priorities
        self.base = cfg["base_topic"]
        self.on_change = on_change or (lambda: None)       # tell the person's open pages Focus changed
        self.log_change = log_change or (lambda *a: None)  # (action, target, detail) into the change log
        self.clock = clock
        self.client = client_factory(f"priority-hub-{node_id(self.base)}")
        self.connected = False
        self.state, self.error, self.last_sent = "connecting", "", None
        self.known: dict[str, dict] | None = None  # what was last published: key -> item payload
        self.summary: dict | None = None
        self.commands: list[float] = []  # times of changes made from Home Assistant, for the hourly cap
        self.work: queue.Queue = queue.Queue()
        self.wake = threading.Event()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, name=f"mqtt-{user}", daemon=True)

    # ------------------------------------------------------------ connection

    def start(self) -> None:
        c, cfg = self.client, self.cfg
        c.on_connect, c.on_disconnect, c.on_message = self._connected, self._disconnected, self._message
        c.on_connect_fail = self._unreachable
        c.will_set(f"{self.base}/status", "offline", qos=1, retain=True)
        if cfg.get("username"):
            c.username_pw_set(cfg["username"], cfg.get("password") or None)
        if cfg.get("tls"):
            c.tls_set()
        c.reconnect_delay_set(min_delay=2, max_delay=300)
        c.connect_async(cfg["host"], cfg["port"], keepalive=60)
        c.loop_start()
        self.thread.start()

    def stop(self) -> None:
        self.stopped.set()
        self.wake.set()
        try:
            if self.connected:
                self.client.publish(f"{self.base}/status", "offline", qos=1, retain=True)
            self.client.disconnect()
            self.client.loop_stop()
        except Exception:
            log.debug("mqtt stop", exc_info=True)

    def _connected(self, client, userdata, flags, reason, properties=None) -> None:
        if getattr(reason, "is_failure", False):
            self.state, self.error = "error", f"the broker refused the connection: {reason}"
            log.warning("mqtt for user %s: %s", self.user, self.error)
            return
        self.connected, self.state, self.error = True, "connected", ""
        client.subscribe(f"{self.base}/focus/command", qos=1)
        client.subscribe(f"{self.base}/focus/item/+", qos=1)  # retained items from before: stale ones are cleared
        self._pub("status", "online", retain=True)
        self._discovery()
        self.summary = None  # publish the current state again
        self.work.put(("resend", None))
        self.wake.set()

    def _unreachable(self, client, userdata) -> None:
        """The broker didn't answer at all (wrong address, nothing listening, a firewall): say so, and keep trying."""
        self.connected = False
        self.state = "error"
        self.error = (f"can't reach {self.cfg['host']}:{self.cfg['port']} (no broker answered; check the address, "
                      "that the broker is running, and that a firewall lets the NAS reach that port); retrying")

    def _disconnected(self, client, userdata, flags, reason, properties=None) -> None:
        self.connected = False
        if not self.stopped.is_set() and self.state != "error":  # a refusal (wrong password) stays what Settings shows
            self.state, self.error = "connecting", f"disconnected ({reason}); retrying"

    def _pub(self, sub: str, payload, retain: bool = False) -> None:
        if not isinstance(payload, str):
            payload = json.dumps(payload, separators=(",", ":"))
        self.client.publish(f"{self.base}/{sub}", payload, qos=1, retain=retain)
        self.last_sent = self.clock()

    def _message(self, client, userdata, msg) -> None:
        topic = msg.topic
        if topic == f"{self.base}/focus/command":
            self.work.put(("command", bytes(msg.payload)))
            self.wake.set()
        elif topic.startswith(f"{self.base}/focus/item/") and msg.payload:
            self.work.put(("retained", topic.rsplit("/", 1)[1]))
            self.wake.set()

    # ------------------------------------------------------------ Home Assistant's discovery

    def _discovery(self) -> None:
        node, who = node_id(self.base), self.cfg.get("display_name") or self.base
        device = {"identifiers": [node], "name": f"Priority Hub {who}", "manufacturer": "Priority Hub"}
        avail = {"availability_topic": f"{self.base}/status"}

        def config(component, obj, body):
            self.client.publish(f"homeassistant/{component}/{node}/{obj}/config",
                                json.dumps({**body, "unique_id": f"{node}_{obj}", "device": device}), qos=1, retain=True)

        config("binary_sensor", "status", {"name": "Connected", "state_topic": f"{self.base}/status",
                                           "payload_on": "online", "payload_off": "offline",
                                           "device_class": "connectivity"})
        config("sensor", "open", {"name": "Focus open", "state_topic": f"{self.base}/focus/summary",
                                  "value_template": "{{ value_json.open }}", "state_class": "measurement",
                                  "icon": "mdi:format-list-checks", **avail})
        for b in BANDS:
            config("sensor", b.lower(), {"name": f"Focus {b}", "state_topic": f"{self.base}/focus/summary",
                                         "value_template": "{{ value_json.%s }}" % b, "state_class": "measurement",
                                         "icon": "mdi:alert-circle-outline" if b == "P1" else "mdi:circle-outline",
                                         **avail})
        config("event", "focus", {"name": "Focus event", "state_topic": f"{self.base}/focus/event",
                                  "event_types": EVENT_TYPES, **avail})

    # ------------------------------------------------------------ the work: changes and commands

    def poke(self) -> None:
        """Focus changed for this person: compare and publish soon."""
        self.work.put(("diff", None))
        self.wake.set()

    def _run(self) -> None:
        last_diff = 0.0
        while not self.stopped.is_set():
            self.wake.wait(timeout=RECHECK_SECONDS)
            self.wake.clear()
            if self.stopped.is_set():
                break
            time.sleep(SETTLE_SECONDS)  # a burst of changes is one comparison
            jobs = []
            while True:
                try:
                    jobs.append(self.work.get_nowait())
                except queue.Empty:
                    break
            try:
                for kind, arg in jobs:
                    if kind == "command":
                        self._command(arg)
                stale = {arg for kind, arg in jobs if kind == "retained"}
                if jobs or self.clock() - last_diff >= RECHECK_SECONDS - 5:
                    self.diff(resend=any(k == "resend" for k, _ in jobs), retained=stale)
                    last_diff = self.clock()
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                log.exception("mqtt for user %s", self.user)

    def _items(self) -> tuple[dict[str, dict], dict[str, str]]:
        """Open items (key -> item) and every item's status."""
        got = self.p.list("all")["items"]
        return {i["key"]: i for i in got if i.get("status") == "open"}, {i["key"]: i.get("status", "") for i in got}

    def _link(self) -> str:
        return (self.cfg.get("app_url") or "").rstrip("/") + "/#/focus" if self.cfg.get("app_url") else ""

    def _payload(self, i: dict) -> dict:
        out = {"key": i["key"], "band": i.get("band"), "kind": i.get("kind"),
               "kind_label": KIND_LABELS.get(i.get("kind"), "item"), "pinned": bool(i.get("pinned")),
               "due": i.get("due"), "since": iso(i.get("first_seen")), "url": self._link()}
        if self.cfg.get("include_text"):
            out["title"] = (i.get("title") or "")[:200]
            out["why"] = [str(r)[:160] for r in (i.get("reasons") or [])[:3]]
        return out

    def diff(self, resend: bool = False, retained: set[str] | None = None) -> None:
        """Compare the person's Focus with what was last published, and publish the difference."""
        if not self.connected:
            return  # known stays as it was: after reconnecting, the difference since then goes out
        open_items, status = self._items()
        now = {k: self._payload(i) for k, i in open_items.items()}
        first = self.known is None
        known = self.known or {}
        if not first:
            for k in now.keys() - known.keys():
                self._event("new", now[k])
            for k in known.keys() - now.keys():
                st = status.get(k)
                self._event("done" if st == "done" else "snoozed" if st == "snoozed" else "closed", known[k])
                self._pub(f"focus/item/{item_id(k)}", "", retain=True)
            rank = lambda b: BANDS.index(b) if b in BANDS else len(BANDS)
            for k in now.keys() & known.keys():
                if rank(now[k]["band"]) < rank(known[k]["band"]):  # P2 -> P1 is up
                    self._event("raised", now[k])
        for k, body in now.items():
            if first or resend or known.get(k) != body:
                self._pub(f"focus/item/{item_id(k)}", body, retain=True)
        ids = {item_id(k) for k in now}
        for stale in (retained or set()) - ids:  # left over from before a restart
            self._pub(f"focus/item/{stale}", "", retain=True)
        counts = {b: sum(1 for i in open_items.values() if i.get("band") == b) for b in BANDS}
        summary = {"open": len(open_items), **counts}
        if summary != self.summary or resend:
            self._pub("focus/summary", {**summary, "updated": iso(self.clock())}, retain=True)
            self.summary = summary
        self.known = now

    def _event(self, kind: str, body: dict) -> None:
        self._pub("focus/event", {"event_type": kind, **body})

    def _command(self, raw: bytes) -> None:
        try:
            cmd = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._result({}, False, "the command must be JSON")
        if not isinstance(cmd, dict):
            return self._result({}, False, "the command must be a JSON object")
        rid = cmd.get("request_id") if isinstance(cmd.get("request_id"), str) else ""
        reply = {"request_id": rid[:64]}
        key, action, sent = cmd.get("key"), cmd.get("action"), cmd.get("sent")
        if not self.cfg.get("commands"):
            return self._result(reply, False, "commands from Home Assistant are turned off in Priority Hub")
        if action not in ACTIONS:
            return self._result(reply, False, f"action must be one of {', '.join(ACTIONS)}")
        if not isinstance(key, str) or not key or len(key) > 300:
            return self._result(reply, False, "key is required")
        reply["key"] = key
        if sent is not None:
            if not isinstance(sent, (int, float)) or isinstance(sent, bool):
                return self._result(reply, False, "sent must be a Unix time")
            if self.clock() - sent > STALE_COMMAND_SECONDS:
                return self._result(reply, False, "the command is more than 5 minutes old; ignored")
        open_items, status = self._items()
        item = open_items.get(key)
        if action == "details":
            if not item:
                return self._result(reply, False, "no open Focus item has that key")
            return self._result({**reply, **self._payload(item)}, True)
        if status.get(key) not in ("open", "snoozed"):
            return self._result(reply, False, "no open or snoozed Focus item has that key")
        now = self.clock()
        self.commands = [t for t in self.commands if now - t < 3600]
        limit = self.cfg.get("commands_per_hour", 30)
        if len(self.commands) >= limit:
            return self._result(reply, False, f"Home Assistant has made {len(self.commands)} changes in the last hour, "
                                              f"the limit set in Priority Hub ({limit} an hour); try again later")
        if action == "done":
            changes = {"done": True}
        elif action in ("pin", "unpin"):
            changes = {"pinned": action == "pin"}
        else:
            until = cmd.get("until", now + 86400)
            if isinstance(until, str):
                try:
                    until = datetime.fromisoformat(until.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    return self._result(reply, False, "until must be a Unix time or an ISO date and time")
            if not isinstance(until, (int, float)) or isinstance(until, bool) or not now < until <= now + MAX_SNOOZE_DAYS * 86400:
                return self._result(reply, False, f"until must be in the next {MAX_SNOOZE_DAYS} days")
            changes = {"snoozed_until": float(until)}
        title = (item or {}).get("title", "")
        self.p.set_state(key, changes, title)
        self.commands.append(now)
        self.log_change("focus.state", key, json.dumps({**changes, "action": action})[:300])
        self.on_change()
        self._result({**reply, "action": action}, True)

    def _result(self, reply: dict, ok: bool, error: str = "") -> None:
        if self.connected:
            self._pub("focus/result", {**reply, "ok": ok, **({"error": error} if error else {})})

    def status(self) -> dict:
        return {"state": self.state, "error": self.error, "base_topic": self.base, "last_sent": iso(self.last_sent),
                "open": (self.summary or {}).get("open")}


class Bridges:
    """Everyone's bridges: started, restarted when their settings change, stopped when they turn it off."""

    def __init__(self, db, priorities_for, tokens=None, events=None, client_factory=paho_client):
        self.db, self.priorities_for, self.tokens, self.events = db, priorities_for, tokens, events
        self.client_factory = client_factory
        self.running: dict[int, tuple[str, Bridge]] = {}
        self.lock = threading.RLock()
        if events is not None:
            events.listen(self._heard)

    def _heard(self, user: int, topic: str) -> None:
        if topic == "focus":
            with self.lock:
                b = self.running.get(user)
            if b:
                b[1].poke()

    def config(self, user: int) -> dict | None:
        """A person's broker settings with their password, or None when it's off for them."""
        s = self.db.settings(user)
        if not s.get("mqtt_host"):
            return None
        name = (self.db.user(user) or {}).get("name", "")
        app = (self.db.settings(user).get("agent_hub_url") or "").replace(":8767", ":8765")
        return {"host": s["mqtt_host"], "port": s["mqtt_port"], "tls": s["mqtt_tls"], "username": s["mqtt_username"],
                "password": self.db.secrets.get_or_none(user, "mqtt/password") or "",
                "base_topic": s["mqtt_base_topic"] or default_topic(user, name), "include_text": s["mqtt_include_text"],
                "commands": s["mqtt_commands"], "commands_per_hour": s["mqtt_commands_per_hour"],
                "display_name": name or f"user {user}", "app_url": app}

    def topics_in_use(self, except_user: int | None = None) -> dict[str, int]:
        out = {}
        for u in self.db.users():
            if u["id"] == except_user:
                continue
            s = self.db.settings(u["id"])
            if s.get("mqtt_host"):
                out[s["mqtt_base_topic"] or default_topic(u["id"], u["name"])] = u["id"]
        return out

    def reconcile(self) -> None:
        """Start, restart or stop each person's bridge to match their settings."""
        wanted = {}
        taken: dict[str, int] = {}
        for u in self.db.users():
            cfg = self.config(u["id"])
            if cfg is None:
                continue
            if cfg["base_topic"] in taken:  # never two people on one topic
                log.warning("mqtt: user %s's base topic %s is already used by user %s", u["id"], cfg["base_topic"],
                            taken[cfg["base_topic"]])
                continue
            taken[cfg["base_topic"]] = u["id"]
            wanted[u["id"]] = cfg
        with self.lock:
            carried = {}
            for user in list(self.running):
                sig, bridge = self.running[user]
                if user not in wanted or sig != _sig(wanted[user]):
                    bridge.stop()
                    del self.running[user]
                    if user in wanted and bridge.base == wanted[user]["base_topic"]:
                        carried[user] = (bridge.known, bridge.commands)  # changes since then still go out
            for user, cfg in wanted.items():
                if user not in self.running:
                    b = self._make(user, cfg)
                    if user in carried:
                        b.known, b.commands = carried[user]
                    self.running[user] = (_sig(cfg), b)
                    b.start()

    def _make(self, user: int, cfg: dict) -> Bridge:
        def logged(action, target, detail):
            if self.tokens is not None:
                self.tokens.log(user, "", "homeassistant", action, target, detail)

        def changed():
            if self.events is not None:
                self.events.publish(user, "focus")
        return Bridge(user, cfg, self.priorities_for(user), on_change=changed, log_change=logged,
                      client_factory=self.client_factory)

    def status(self, user: int) -> dict:
        with self.lock:
            b = self.running.get(user)
        return b[1].status() if b else {"state": "off"}

    def run(self, every: float = 10) -> None:
        while True:
            try:
                self.reconcile()
            except Exception:
                log.exception("mqtt: reconciling the bridges failed")
            time.sleep(every)

    def test(self, user: int, timeout: float = 8) -> dict:
        """Connect with the person's saved settings, send one message to <base>/test, and say how it went."""
        cfg = self.config(user)
        if cfg is None:
            return {"ok": False, "error": "set a broker address first"}
        done, result = threading.Event(), {}
        c = self.client_factory(f"priority-hub-test-{node_id(cfg['base_topic'])}")

        def connected(client, userdata, flags, reason, properties=None):
            if getattr(reason, "is_failure", False):
                result.update(ok=False, error=f"the broker refused the connection: {reason}")
            else:
                info = client.publish(f"{cfg['base_topic']}/test", json.dumps({"from": "Priority Hub", "at": iso(time.time())}), qos=1)
                try:
                    info.wait_for_publish(timeout=timeout / 2)
                except Exception:
                    pass
                result.update(ok=True, topic=f"{cfg['base_topic']}/test")
            done.set()
        c.on_connect = connected
        if cfg["username"]:
            c.username_pw_set(cfg["username"], cfg["password"] or None)
        try:
            if cfg["tls"]:
                c.tls_set()
            c.connect_async(cfg["host"], cfg["port"], keepalive=30)
            c.loop_start()
            if not done.wait(timeout):
                result.update(ok=False, error=f"no answer from {cfg['host']}:{cfg['port']} within {int(timeout)} seconds")
        except Exception as e:
            result.update(ok=False, error=f"{type(e).__name__}: {e}")
        finally:
            try:
                c.disconnect()
                c.loop_stop()
            except Exception:
                pass
        return result


def _sig(cfg: dict) -> str:
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
