"""Encryption at rest for owner-supplied LLM API keys (Fernet: AES-128-CBC + HMAC-SHA256).

The master key lives in a 0600 file next to the other server secrets, or in a systemd credential
(`uacc-master-key`) in production. Plaintext keys exist only in memory for the duration of a call.
"""
import os
import stat
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from .config import SECRETS_DIR

MASTER_FILE = SECRETS_DIR / "master.key"


def init_master() -> bool:
    """Create the master key once (uacc-admin init-master). Never overwrites an existing key."""
    if MASTER_FILE.exists():
        return False
    MASTER_FILE.parent.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(MASTER_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(Fernet.generate_key())
    return True


def _master() -> bytes:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir and (Path(cred_dir) / "uacc-master-key").exists():
        return (Path(cred_dir) / "uacc-master-key").read_bytes().strip()
    if not MASTER_FILE.exists():
        # Fail closed: silently minting a new key would orphan every stored secret.
        raise RuntimeError("UACC master key is missing; restore it from backup or run `uacc-admin init-master`")
    if MASTER_FILE.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise RuntimeError("master key file must be 0600")
    return MASTER_FILE.read_bytes().strip()


def encrypt(plaintext: str) -> bytes:
    return Fernet(_master()).encrypt(plaintext.encode())


def decrypt(ciphertext: bytes) -> str:
    try:
        return Fernet(_master()).decrypt(bytes(ciphertext)).decode()
    except InvalidToken:
        raise RuntimeError("stored key cannot be decrypted with the current master key") from None


def encrypt_bytes(data: bytes) -> bytes:
    """Binary data (a Chat attachment's original) under the same master key; Fernet tokens are bytes either way."""
    return Fernet(_master()).encrypt(bytes(data))


def decrypt_bytes(ciphertext: bytes) -> bytes:
    try:
        return Fernet(_master()).decrypt(bytes(ciphertext))
    except InvalidToken:
        raise RuntimeError("stored data cannot be decrypted with the current master key") from None
