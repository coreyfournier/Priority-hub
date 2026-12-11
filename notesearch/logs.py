"""Logging for every service: lines on stderr as before and, when GELF_URL is set, each record also sent to Graylog.

GELF_URL is udp://HOST:PORT (a Graylog "GELF UDP" input, usually port 12201). In Graylog, `source` is the service
(notesearch-hub, notesearch-enricher, ...; LOG_SOURCE overrides it), and each message carries app=priority-hub,
service, logger, level_name, thread, file, line and function; an exception's traceback is the full message. Sending
never blocks or fails the service: UDP, compressed, split into GELF chunks when large, errors ignored.
"""
import json
import logging
import os
import socket
import struct
import sys
import zlib
from urllib.parse import urlsplit

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
APP = "priority-hub"
_CHUNK = 8000         # bytes of payload per UDP datagram (Graylog accepts up to 8192 with the 12-byte header)
_MAX_CHUNKS = 128     # GELF's limit
# syslog severities, as GELF uses them
_LEVELS = {logging.CRITICAL: 2, logging.ERROR: 3, logging.WARNING: 4, logging.INFO: 6, logging.DEBUG: 7}


class GelfUdpHandler(logging.Handler):
    """Sends each record to Graylog as a GELF 1.1 message over UDP."""

    def __init__(self, host: str, port: int, source: str, service: str):
        super().__init__()
        self.address, self.source, self.service = (host, port), source, service
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def message(self, record: logging.LogRecord) -> dict:
        text = record.getMessage()
        msg = {"version": "1.1", "host": self.source, "short_message": text.split("\n", 1)[0][:1000] or "(empty)",
               "timestamp": round(record.created, 3), "level": _LEVELS.get(record.levelno, 6),
               "_app": APP, "_service": self.service, "_logger": record.name, "_level_name": record.levelname,
               "_thread": record.threadName, "_file": record.pathname, "_line": record.lineno,
               "_function": record.funcName}
        full = text
        if record.exc_info:
            full += "\n" + logging.Formatter().formatException(record.exc_info)
            msg["_exception"] = record.exc_info[0].__name__ if record.exc_info[0] else ""
        if full != msg["short_message"]:
            msg["full_message"] = full
        return msg

    def datagrams(self, record: logging.LogRecord) -> list[bytes]:
        data = zlib.compress(json.dumps(self.message(record), default=str).encode("utf-8"))
        if len(data) <= _CHUNK:
            return [data]
        parts = [data[i:i + _CHUNK] for i in range(0, len(data), _CHUNK)][:_MAX_CHUNKS]
        mid = os.urandom(8)
        return [b"\x1e\x0f" + mid + struct.pack("BB", i, len(parts)) + p for i, p in enumerate(parts)]

    def emit(self, record: logging.LogRecord) -> None:
        try:
            for d in self.datagrams(record):
                self.sock.sendto(d, self.address)
        except Exception:  # noqa: BLE001 - logging must never break the service
            pass


def gelf_handler(service: str, url: str | None = None) -> GelfUdpHandler | None:
    """The Graylog handler for GELF_URL, or None when it is unset or not udp://host:port."""
    url = url if url is not None else os.environ.get("GELF_URL", "")
    if not url:
        return None
    u = urlsplit(url)
    if u.scheme != "udp" or not u.hostname or not u.port:
        print(f"GELF_URL must be udp://HOST:PORT, not {url!r}; not sending logs to Graylog", file=sys.stderr)
        return None
    source = os.environ.get("LOG_SOURCE") or f"notesearch-{service}"
    return GelfUdpHandler(u.hostname, u.port, source, service)


def setup(service: str, fmt: str = FORMAT) -> None:
    """Configure the root logger for a service (stderr, plus Graylog when GELF_URL is set)."""
    logging.basicConfig(level=logging.INFO, format=fmt)
    h = gelf_handler(service)
    if h:
        logging.getLogger().addHandler(h)
        logging.getLogger(__name__).info("logs also go to Graylog at %s:%s as %s", *h.address, h.source)


def uvicorn_config(level: str = "WARNING") -> dict:
    """uvicorn's logging: its errors (an exception in a request) go through the root logger, so they reach Graylog too;
    access lines (at INFO) stay on stderr only, so health checks and page loads don't flood Graylog."""
    return {"version": 1, "disable_existing_loggers": False,
            "formatters": {"plain": {"format": FORMAT}},
            "handlers": {"stderr": {"class": "logging.StreamHandler", "formatter": "plain", "stream": "ext://sys.stderr"}},
            "loggers": {"uvicorn": {"level": level, "handlers": [], "propagate": True},
                        "uvicorn.access": {"level": level, "handlers": ["stderr"], "propagate": False}}}
