"""Logs to Graylog: GELF_URL off by default; each record a GELF 1.1 message whose source is the service, with the app,
service, logger and level as fields and a traceback as the full message; large messages split into GELF chunks."""
import json
import logging
import logging.config
import os
import socket
import zlib

from notesearch import logs

os.environ.pop("GELF_URL", None)
os.environ.pop("LOG_SOURCE", None)
assert logs.gelf_handler("hub") is None
assert logs.gelf_handler("hub", "http://example.com:12201") is None  # only udp://host:port
assert logs.gelf_handler("hub", "udp://example.com") is None

rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
rx.bind(("127.0.0.1", 0))
rx.settimeout(5)
h = logs.gelf_handler("hub", f"udp://127.0.0.1:{rx.getsockname()[1]}")
assert h.source == "notesearch-hub" and h.service == "hub"
log = logging.getLogger("notesearch.test")
log.propagate = False
log.addHandler(h)
log.setLevel(logging.INFO)


def receive() -> dict:
    first = rx.recv(9000)
    if first[:2] != b"\x1e\x0f":
        return json.loads(zlib.decompress(first))
    parts = {first[10]: first[12:]}
    total = first[11]
    while len(parts) < total:
        d = rx.recv(9000)
        assert d[2:10] == first[2:10]  # same message id
        parts[d[10]] = d[12:]
    return json.loads(zlib.decompress(b"".join(parts[i] for i in range(total))))


log.info("published %s snapshot", "code")
m = receive()
assert m["version"] == "1.1" and m["host"] == "notesearch-hub" and m["short_message"] == "published code snapshot"
assert m["level"] == 6 and m["_app"] == "priority-hub" and m["_service"] == "hub" and m["_logger"] == "notesearch.test"
assert m["_level_name"] == "INFO" and "full_message" not in m and m["_line"] > 0
print("info message ok")

try:
    {}["missing"]
except KeyError:
    log.exception("sync failed")
m = receive()
assert m["level"] == 3 and m["short_message"] == "sync failed" and m["_exception"] == "KeyError"
assert "Traceback" in m["full_message"] and "missing" in m["full_message"]
print("exception with traceback ok")

big = os.urandom(30000).hex()  # doesn't compress: several chunks
log.warning("big\n%s", big)
m = receive()
assert m["short_message"] == "big" and m["full_message"].endswith(big) and m["level"] == 4
print("chunked message ok")

os.environ["LOG_SOURCE"] = "nas-hub"
assert logs.gelf_handler("hub", "udp://127.0.0.1:9").source == "nas-hub"
h.address = ("127.0.0.1", 1)  # nothing listening: sending must never raise
log.error("lost")

# uvicorn's errors go through the root logger (to Graylog); its access lines stay on stderr only
logging.config.dictConfig(logs.uvicorn_config("INFO"))
assert logging.getLogger("uvicorn").propagate and not logging.getLogger("uvicorn.access").propagate
assert logging.getLogger("uvicorn.error").getEffectiveLevel() == logging.INFO
print("ALL GELF CHECKS PASSED")
