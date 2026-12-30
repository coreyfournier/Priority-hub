"""The vault: secrets (connector tokens, broker passwords) encrypted before they are stored in hub.db.

The master key is a file outside the database and its backups (VAULT_KEY_FILE, mounted read-only into the hub):
one base64 key of 32 bytes per line, the first the current one. Older lines only decrypt; at start-up every secret
is re-encrypted with the current key, so changing the key = put a new first line, keep the old one until the hub
has restarted once, then remove it.

Each person's key is derived from the master key and their user id (HKDF), and each value is bound to its owner and
its name (AES-256-GCM associated data): a value copied to another person's row, or another name, does not decrypt.
Without a readable key the vault is locked: stored secrets can't be read and new ones can't be saved, and Settings
says so. Nothing here touches SQL; the vault's table is the "vault" repository (hub/repos/vault.py).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_KEY_FILE = "/run/secrets/vault.key"


class VaultLocked(ValueError):
    """The key is missing or unreadable, so secrets can't be read or saved."""


def new_key() -> str:
    """A new master key, as a line for the key file."""
    return base64.b64encode(os.urandom(32)).decode()


def key_id(master: bytes) -> str:
    """A short name for a key, stored with each value (never the key itself)."""
    return hashlib.sha256(b"priority-hub-vault-id" + master).hexdigest()[:12]


class Vault:
    def __init__(self, keys: list[bytes] | None = None, problem: str = ""):
        self.keys = {key_id(k): k for k in keys or []}
        self.current = key_id(keys[0]) if keys else ""
        self.problem = problem if not keys else ""

    @classmethod
    def from_file(cls, path: str | Path | None = None) -> "Vault":
        path = Path(path or os.environ.get("VAULT_KEY_FILE") or DEFAULT_KEY_FILE)
        try:
            text = path.read_text(encoding="ascii")
        except (OSError, UnicodeDecodeError) as e:
            return cls(problem=f"no readable key at {path} ({type(e).__name__})")
        keys = []
        for n, line in enumerate((x.strip() for x in text.splitlines()), 1):
            if not line or line.startswith("#"):
                continue
            try:
                k = base64.b64decode(line, validate=True)
            except (binascii.Error, ValueError):
                k = b""
            if len(k) != 32:
                return cls(problem=f"line {n} of {path} is not a base64 key of 32 bytes")
            keys.append(k)
        if not keys:
            return cls(problem=f"{path} holds no key")
        return cls(keys)

    @property
    def unlocked(self) -> bool:
        return bool(self.current)

    def state(self) -> dict:
        """For Settings: whether secrets can be used, and why not. Never the key."""
        return {"unlocked": self.unlocked, "key_id": self.current, "keys": len(self.keys), "problem": self.problem}

    def _user_key(self, kid: str, user: int) -> bytes:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"priority-hub-vault",
                    info=f"user:{int(user)}".encode()).derive(self.keys[kid])

    @staticmethod
    def _aad(user: int, name: str) -> bytes:
        return f"{int(user)}\x00{name}".encode()

    def encrypt(self, user: int, name: str, value: str) -> dict:
        """{kid, nonce, ct} for the repository. Raises VaultLocked."""
        if not self.unlocked:
            raise VaultLocked(self.locked_message())
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = os.urandom(12)
        ct = AESGCM(self._user_key(self.current, user)).encrypt(nonce, value.encode(), self._aad(user, name))
        return {"kid": self.current, "nonce": nonce, "ct": ct}

    def decrypt(self, user: int, name: str, row: dict) -> str:
        """The value, from a stored {kid, nonce, ct}. Raises VaultLocked when its key isn't loaded, ValueError when it
        doesn't decrypt (tampered, or moved to another person or name)."""
        if row["kid"] not in self.keys:
            raise VaultLocked(self.locked_message() if not self.unlocked else
                              f"a secret was encrypted with key {row['kid']}, which isn't in the key file")
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        try:
            return AESGCM(self._user_key(row["kid"], user)).decrypt(row["nonce"], row["ct"], self._aad(user, name)).decode()
        except InvalidTag:
            raise ValueError(f"the secret {name} does not decrypt") from None

    def locked_message(self) -> str:
        return ("The vault is locked, so secrets can't be read or saved: " + (self.problem or "no key loaded")
                + ". An admin puts the key file on the NAS (see README, \"The vault\").")


class Secrets:
    """One person's or everyone's secrets: the vault's crypto over the vault repository."""

    def __init__(self, vault: Vault, repo):
        self.vault, self.repo = vault, repo

    def get(self, user: int, name: str) -> str | None:
        row = self.repo.get(user, name)
        return None if row is None else self.vault.decrypt(user, name, row)

    def get_or_none(self, user: int, name: str) -> str | None:
        """The value, or None when it isn't stored or can't be read now (the vault is locked)."""
        try:
            return self.get(user, name)
        except ValueError as e:
            log.warning("secret %s for user %s not available: %s", name, user, e)
            return None

    def put(self, user: int, name: str, value: str) -> None:
        self.repo.put(user, name, **self.vault.encrypt(user, name, value))

    def delete(self, user: int, name: str) -> None:
        self.repo.delete(user, name)

    def delete_prefix(self, user: int, prefix: str) -> None:
        self.repo.delete_prefix(user, prefix)

    def names(self, user: int, prefix: str = "") -> set[str]:
        """The names stored for a person (they're not secret; the values are)."""
        return set(self.repo.names(user, prefix))

    def reencrypt(self) -> int:
        """Re-encrypt every value not under the current key (after the key file gained a new first line)."""
        if not self.vault.unlocked:
            return 0
        n = 0
        for row in self.repo.not_under(self.vault.current):
            if row["kid"] not in self.vault.keys:
                log.warning("secret %s for user %s uses key %s, which isn't in the key file", row["name"], row["user_id"],
                            row["kid"])
                continue
            try:
                value = self.vault.decrypt(row["user_id"], row["name"], row)
            except ValueError as e:  # damaged: left as it is, never a reason not to start
                log.warning("secret %s for user %s not re-encrypted: %s", row["name"], row["user_id"], e)
                continue
            self.repo.put(row["user_id"], row["name"], **self.vault.encrypt(row["user_id"], row["name"], value))
            n += 1
        return n


if __name__ == "__main__":  # python -m notesearch.hub.vault new-key  -> a line for the key file
    import sys
    if sys.argv[1:] == ["new-key"]:
        print(new_key())
    else:
        raise SystemExit("usage: python -m notesearch.hub.vault new-key")
