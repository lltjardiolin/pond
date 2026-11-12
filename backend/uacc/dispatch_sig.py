"""Signed dispatch (audit H1, Fable 2026-10-14).

Every job that makes an agent act carries an HMAC over what the owner authorised: the command, its exact target,
the sha256 of the text, the device that authorised it, and (since migration 014) who authorised it and its
effect class. The worker recomputes it from the database row and
the job payload and refuses anything unsigned or altered, so writing rows into the database is not enough to make
an agent act. The key lives outside the database (systemd credential `uacc-dispatch-key`, else a 0600 file).
"""
import hashlib
import hmac
import os
import secrets
import stat
from pathlib import Path

from .config import SECRETS_DIR

KEY_FILE = SECRETS_DIR / "dispatch.key"


class SignatureError(Exception):
    pass


def init_key() -> bool:
    if KEY_FILE.exists():
        return False
    KEY_FILE.parent.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_hex(32))
    return True


def _key() -> bytes:
    cred = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred and (Path(cred) / "uacc-dispatch-key").exists():
        return (Path(cred) / "uacc-dispatch-key").read_bytes().strip()
    if not KEY_FILE.exists():
        raise SignatureError("dispatch key missing; run `uacc-admin init-master`")
    if KEY_FILE.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SignatureError("dispatch key file must be 0600")
    return KEY_FILE.read_bytes().strip()


def _message(*, command_id, integration_id, profile_key, mode, session_id, session_key, text: str,
             authorised_by, authority: str | None = None, effect: str | None = None) -> bytes:
    digest = hashlib.sha256(text.encode()).hexdigest()
    parts = [str(command_id), integration_id or "", profile_key or "", mode or "", str(session_id or ""),
             session_key or "", digest, str(authorised_by or "")]
    if authority is not None or effect is not None:
        # Who authorised it (owner | card | orchestrator) and its effect class. Rows signed before these existed
        # carry neither, and their message stays byte-identical so they still verify.
        parts += [authority or "", effect or ""]
    return "\x1f".join(parts).encode()


def sign(**fields) -> str:
    return hmac.new(_key(), _message(**fields), hashlib.sha256).hexdigest()


def verify(signature: str | None, **fields) -> None:
    if not signature:
        raise SignatureError("unsigned dispatch")
    if not hmac.compare_digest(signature, sign(**fields)):
        raise SignatureError("dispatch signature mismatch")


# --- email sends (release 3 Task 4) ------------------------------------------------------------------------------
# The same key over a separate message shape (its own leading tag and field count), so an email signature can
# never pass as an agent dispatch signature or the other way round.

def _email_message(*, send_id, proposal_id, account_id, user_id, authorised_by, digest: str) -> bytes:
    return "\x1f".join(["uacc-email-send-v1", str(send_id), str(proposal_id), str(account_id), str(user_id),
                        str(authorised_by), digest]).encode()


def sign_email(**fields) -> str:
    """HMAC over one approved email: its mail_sends row, card, account, owner, the device that tapped Send and the
    sha256 (hex) of the card payload as approved."""
    return hmac.new(_key(), _email_message(**fields), hashlib.sha256).hexdigest()


def verify_email(signature: str | None, **fields) -> None:
    if not signature:
        raise SignatureError("unsigned email send")
    if not hmac.compare_digest(str(signature), sign_email(**fields)):
        raise SignatureError("email send signature mismatch")
