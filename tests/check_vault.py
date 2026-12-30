"""The vault: connector tokens and broker passwords encrypted in hub.db, the key in a file outside it.

1. Saved secrets are encrypted: the database file holds no secret in the clear, and the key is never in it.
2. Each person's values decrypt only for them and only under their own name.
3. Locked (no key, or a bad one): nothing new can be saved, Settings can say why, the rest keeps working.
4. Secrets stored before the vault move into it at start-up; a new first line in the key file re-encrypts everything.
"""
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
KEY = ROOT / "vault.key"
os.environ["VAULT_KEY_FILE"] = str(KEY)

from notesearch.hub.store import HubDB  # noqa: E402
from notesearch.hub.vault import Vault, VaultLocked, new_key  # noqa: E402

TOKEN, PAT = "ghp_" + "s3cret" * 6, "ado-" + "x9" * 20


def ok(cond, what):
    if not cond:
        print("FAILED:", what)
        sys.exit(1)
    print("ok:", what)


def raw(path):
    return Path(path).read_bytes() + (Path(str(path) + "-wal").read_bytes() if Path(str(path) + "-wal").exists() else b"")


# ------------------------------------------------------------------ 1. encrypted at rest

first = new_key()
KEY.write_text(first + "\n")
path = ROOT / "hub" / "hub.db"
db = HubDB(path)
ok(db.vault.state()["unlocked"] and len(db.vault.state()["key_id"]) == 12, "the key file unlocks the vault")
db.save_connector("gh", {"type": "github", "secrets": {"token": TOKEN}})
c = next(x for x in db.connectors() if x["name"] == "gh")
ok(c["secrets_set"] == {"token": True} and "secrets" not in c, "the page sees that a token is set, never the token")
ok(db.connectors_with_secrets()[0]["secrets"] == {"token": TOKEN}, "the hub and the collector get it back")
db.conn.execute("PRAGMA wal_checkpoint(FULL)")
blob = raw(path)
ok(TOKEN.encode() not in blob and b"s3cret" not in blob, "the database file holds no token in the clear")
ok(first.encode() not in blob, "nor the key")
ok(db.conn.execute("SELECT secrets FROM connectors WHERE name = 'gh'").fetchone()[0] == "{}", "the old column stays empty")
db.save_connector("gh", {"secrets": {"token": ""}})
ok(db.connectors_with_secrets()[0]["secrets"] == {"token": TOKEN}, "an empty field keeps the stored token")

# ------------------------------------------------------------------ 2. bound to the person and the name

s = db.secrets
s.put(2, "mqtt/password", "broker-pw-2")
row = db.repo("vault").get(2, "mqtt/password")
ok(s.get(2, "mqtt/password") == "broker-pw-2", "a person's own value decrypts")
db.repo("vault").put(3, "mqtt/password", **row)
try:
    s.get(3, "mqtt/password")
    moved = False
except ValueError:
    moved = True
ok(moved, "copied to another person's row, it does not decrypt")
db.repo("vault").put(2, "connector/x/token", **row)
try:
    s.get(2, "connector/x/token")
    renamed = False
except ValueError:
    renamed = True
ok(renamed, "copied to another name, it does not decrypt")
ok(Vault.from_file(KEY)._user_key(db.vault.current, 1) != Vault.from_file(KEY)._user_key(db.vault.current, 2),
   "each person has their own key")
db.save_connector("gone", {"type": "github", "secrets": {"token": "t"}})
db.delete_connector("gone", purge=False)
ok(not s.names(1, "connector/gone/"), "deleting a connector deletes its secrets")

# ------------------------------------------------------------------ 3. locked

KEY.write_text("not a key\n")
locked = HubDB(path)
st = locked.vault.state()
ok(not st["unlocked"] and "line 1" in st["problem"], f"a bad key file locks the vault and says why: {st['problem']}")
c = next(x for x in locked.connectors() if x["name"] == "gh")
ok(c["secrets_set"] == {"token": True}, "locked: Settings still knows a token is stored")
ok(locked.connectors_with_secrets()[0]["secrets"] == {}, "locked: it can't be read")
try:
    locked.save_connector("gh", {"secrets": {"token": "new"}})
    refused = ""
except ValueError as e:
    refused = str(e)
ok("vault is locked" in refused, f"locked: a new token is refused, saying why: {refused}")
ok(locked.save_connector("gh", {"interval_minutes": 30})["interval_minutes"] == 30, "locked: other changes still work")
try:
    locked.secrets.put(1, "mqtt/password", "x")
    put_refused = False
except VaultLocked:
    put_refused = True
ok(put_refused, "locked: nothing can be put in the vault")
os.environ["VAULT_KEY_FILE"] = str(ROOT / "missing.key")
ok("no readable key" in HubDB(path).vault.state()["problem"], "no key file at all: locked")
os.environ["VAULT_KEY_FILE"] = str(KEY)

# ------------------------------------------------------------------ 4. moving in, and changing the key

old = ROOT / "old" / "hub.db"
old.parent.mkdir()
con = sqlite3.connect(old)
con.close()
KEY.write_text(first + "\n")
pre = HubDB(old)
pre.conn.execute("INSERT INTO connectors (user_id, name, type, runs_on, enabled, interval_minutes, settings, secrets, created) "
                 "VALUES (1, 'ado', 'azure_devops', 'nas', 1, 15, '{}', ?, 0)", ('{"pat": "%s"}' % PAT,))
pre.conn.commit()
pre.conn.close()
moved_in = HubDB(old)
ok(moved_in.connectors_with_secrets()[0]["secrets"] == {"pat": PAT}, "a token stored before the vault still works")
ok(moved_in.conn.execute("SELECT secrets FROM connectors WHERE name = 'ado'").fetchone()[0] == "{}", "and is moved into it")
moved_in.conn.execute("PRAGMA wal_checkpoint(FULL)")
ok(PAT.encode() not in raw(old), "leaving no plain copy in the file")

second = new_key()
KEY.write_text(second + "\n" + first + "\n")
rotated = HubDB(path)
kids = {r["name"]: r["kid"] for r in rotated.sql.rows("SELECT name, kid FROM vault WHERE user_id = 1")}
ok(set(kids.values()) == {rotated.vault.current}, "a new first line in the key file re-encrypts every secret with it at start-up")
ok(rotated.secrets.get(2, "mqtt/password") == "broker-pw-2", "everyone's")
ok(rotated.repo("vault").get(3, "mqtt/password")["kid"] != rotated.vault.current,
   "a damaged value is left as it is, and the hub still starts")
ok(rotated.connectors_with_secrets()[0]["secrets"] == {"token": TOKEN}, "and they still read back")
KEY.write_text(second + "\n")
ok(HubDB(path).connectors_with_secrets()[0]["secrets"] == {"token": TOKEN}, "the old key can then be removed")
print("all good")
