"""Waking the GPU PC: when AI work is queued and no agent is checking in, send a wake-on-LAN packet and hold the work
for a while so the PC can take it, then fall back.

The PC runs the offload agent (offload/). It goes back to sleep by itself when it has had no jobs for a while (the
sleep-when-idle helper next to the agent), so the NAS only ever has to wake it.

States, as the System page shows them:
- off       wake-on-LAN is turned off or has no network-card address
- awake     an agent checked in within the last minute
- waking    a wake packet went out and the work is being held for the PC
- asleep    no agent, and nothing is waiting for one
- no answer the PC did not check in after the last wake; work falls back until the next try
"""
import logging
import re
import socket
import time
from collections import deque

log = logging.getLogger("notesearch.enricher")

DEFAULTS = {
    "enabled": False,
    "mac": "",                       # the PC's wired network card, e.g. 00:11:22:33:44:55
    "broadcast": "255.255.255.255",  # the LAN's broadcast address, e.g. 192.168.1.255 (needed from inside Docker)
    "port": 9,
    "wait_seconds": 180,             # how long work waits for the PC to check in before falling back
    "retry_minutes": 10,             # after a wake gets no answer, how long before trying again
    "fallback": "nas",               # where background AI work runs when the PC is not there: FALLBACKS
}
FALLBACKS = {
    "nas": "The NAS's own model",
    "nas_cloud": "The NAS's own model, then the cloud if the NAS can't",
    "cloud": "The cloud model first, then the NAS",
    "cloud_only": "The cloud model only (the NAS isn't used)",
}
RESEND_EVERY = 60  # a packet can get lost: send again while still waiting
_MAC = re.compile(r"^([0-9a-f]{2})[:\-]?([0-9a-f]{2})[:\-]?([0-9a-f]{2})[:\-]?([0-9a-f]{2})[:\-]?([0-9a-f]{2})"
                  r"[:\-]?([0-9a-f]{2})$")
_IPV4 = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")


def parse_mac(text: str) -> bytes:
    m = _MAC.match(text.strip().lower())
    if not m:
        raise ValueError("the network-card address must look like 00:11:22:33:44:55")
    return bytes(int(x, 16) for x in m.groups())


def magic_packet(mac: str) -> bytes:
    return b"\xff" * 6 + parse_mac(mac) * 16


def send_packet(mac: str, broadcast: str, port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.sendto(magic_packet(mac), (broadcast, port))


def validate(changes: dict, current: dict) -> dict:
    """The settings after applying changes; ValueError on anything invalid."""
    unknown = set(changes) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"unknown wake settings: {', '.join(sorted(unknown))}")
    out = {**current, **changes}
    if not isinstance(out["enabled"], bool):
        raise ValueError("enabled must be true or false")
    if not isinstance(out["mac"], str):
        raise ValueError("mac must be text")
    if out["mac"].strip():
        out["mac"] = ":".join(f"{b:02x}" for b in parse_mac(out["mac"]))
    else:
        out["mac"] = ""
    if out["enabled"] and not out["mac"]:
        raise ValueError("set the PC's network-card address before turning wake-on-LAN on")
    m = _IPV4.match(str(out["broadcast"]).strip())
    if not m or any(int(x) > 255 for x in m.groups()):
        raise ValueError("broadcast must be an IPv4 address such as 192.168.1.255")
    out["broadcast"] = str(out["broadcast"]).strip()
    for key, lo, hi in (("port", 1, 65535), ("wait_seconds", 10, 3600), ("retry_minutes", 1, 1440)):
        v = out[key]
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            raise ValueError(f"{key} must be a whole number from {lo} to {hi}")
    if out["fallback"] not in FALLBACKS:
        raise ValueError(f"fallback must be one of: {', '.join(FALLBACKS)}")
    return out


class Events:
    """The last few things that happened to the GPU PC, newest last, for the System page."""

    def __init__(self, size: int = 30, clock=time.time):
        self.items: deque[dict] = deque(maxlen=size)
        self.clock = clock

    def add(self, text: str) -> None:
        self.items.append({"at": self.clock(), "text": text})
        log.info("GPU PC: %s", text)

    def list(self) -> list[dict]:
        return list(self.items)


class Waker:
    def __init__(self, settings, queue, events: Events, send=send_packet, clock=time.monotonic):
        self.settings = settings  # callable: the current wake settings
        self.queue = queue        # ollama.AgentQueue: alive() says whether an agent is checking in
        queue.waker = self
        self.events = events
        self.send = send
        self.clock = clock
        self.waiting_since: float | None = None
        self.sent_at: float | None = None
        self.gave_up_at: float | None = None
        self.last_wake_seconds: float | None = None  # how long the last wake took, packet to check-in
        self.last_error: str | None = None

    def _send(self, s: dict, why: str) -> bool:
        try:
            self.send(s["mac"], s["broadcast"], s["port"])
            self.sent_at = self.clock()
            self.last_error = None
            self.events.add(why)
            return True
        except OSError as e:
            self.last_error = f"could not send the wake packet: {e}"
            self.events.add(self.last_error)
            return False

    def hold(self) -> bool:
        """Called when background AI work is waiting. True: hold the work, the PC is being woken. False: go ahead
        (the PC is awake, waking is off, or the wait ran out and the work falls back)."""
        now = self.clock()
        if self.queue.alive():
            if self.waiting_since is not None:
                self.last_wake_seconds = now - self.waiting_since
                self.events.add(f"checked in {round(self.last_wake_seconds)} s after the wake packet")
            self.waiting_since = self.gave_up_at = None
            return False
        s = self.settings()
        if not s["enabled"] or not s["mac"]:
            self.waiting_since = None
            return False
        if self.gave_up_at is not None and now - self.gave_up_at < s["retry_minutes"] * 60:
            return False
        if self.waiting_since is None:
            self.gave_up_at = None
            if not self._send(s, "work is waiting: sent a wake packet"):
                self.gave_up_at = now
                return False
            self.waiting_since = now
            return True
        if now - self.waiting_since >= s["wait_seconds"]:
            self.waiting_since, self.gave_up_at = None, now
            self.events.add(f"did not check in within {s['wait_seconds']} s; work falls back "
                            f"({FALLBACKS[s['fallback']].lower()}) and the next try is in {s['retry_minutes']} min")
            return False
        if self.sent_at is None or now - self.sent_at >= RESEND_EVERY:
            self._send(s, "still waiting: sent the wake packet again")
        return True

    def wake_now(self) -> str | None:
        """A wake packet now (the System page's button); the error text, or None."""
        s = self.settings()
        if not s["mac"]:
            return "set the PC's network-card address first"
        self.gave_up_at = None
        return None if self._send(s, "wake packet sent from the System page") else self.last_error

    def state(self) -> str:
        s = self.settings()
        if self.queue.alive():
            return "awake"
        if not s["enabled"] or not s["mac"]:
            return "off"
        if self.waiting_since is not None:
            return "waking"
        if self.gave_up_at is not None and self.clock() - self.gave_up_at < s["retry_minutes"] * 60:
            return "no answer"
        return "asleep"

    def describe(self) -> dict:
        now = self.clock()
        return {"state": self.state(), "settings": self.settings(), "fallbacks": FALLBACKS,
                "waiting_seconds": None if self.waiting_since is None else round(now - self.waiting_since),
                "last_wake_seconds": None if self.last_wake_seconds is None else round(self.last_wake_seconds),
                "retry_in_seconds": None if self.gave_up_at is None else
                max(0, round(self.settings()["retry_minutes"] * 60 - (now - self.gave_up_at))),
                "last_error": self.last_error}
