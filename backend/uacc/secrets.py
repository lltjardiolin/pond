"""Server-side secret resolution. Values are read at call time and never logged or returned to clients.

A profile's `secret_ref` is one of:
    hermes-env:<path>   API_SERVER_KEY line of a Hermes .env (follows rotations, no plaintext copy)
    cred:<name>         systemd encrypted credential under $CREDENTIALS_DIRECTORY (production)
    file:<path>         a 0600 file holding only the value
    vault:<path>        a 0600 file holding the value encrypted with the UACC master key (see vault.py)
"""
import os
import stat
from pathlib import Path


class SecretUnavailable(Exception):
    """The reference is missing, unreadable, or too permissive. Never carries the value."""


def _read_private(path: Path) -> str:
    try:
        st = path.stat()
    except OSError as exc:
        raise SecretUnavailable(f"{path}: {type(exc).__name__}") from None
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SecretUnavailable(f"{path}: permissions must be 0600")
    return path.read_text()


def resolve(ref: str | None) -> str:
    if not ref:
        raise SecretUnavailable("no secret configured")
    scheme, _, rest = ref.partition(":")
    if scheme == "hermes-env":
        for line in _read_private(Path(rest)).splitlines():
            if line.startswith("API_SERVER_KEY="):
                value = line.split("=", 1)[1].strip().strip("\"'")
                if value:
                    return value
        raise SecretUnavailable(f"{rest}: no API_SERVER_KEY")
    if scheme == "cred":
        base = os.environ.get("CREDENTIALS_DIRECTORY")
        if not base:
            raise SecretUnavailable("CREDENTIALS_DIRECTORY not set")
        return _read_private(Path(base) / rest).strip()
    if scheme == "file":
        return _read_private(Path(rest)).strip()
    if scheme == "vault":
        from . import vault
        try:
            return vault.decrypt(_read_private(Path(rest)).strip().encode())
        except RuntimeError as exc:
            raise SecretUnavailable(str(exc)) from None
    raise SecretUnavailable(f"unknown secret scheme {scheme!r}")
