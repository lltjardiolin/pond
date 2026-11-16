"""The curated connector catalog (Release 3.4 Task 7, spec 18.3 and section 7 item 4): config/connectors.json.

Each entry says who runs the service, what it reads, where the app may reach it (`base_url`, `hosts`: the only names
uacc.outbound's catalog client connects to) and every action with its effect class. Only `read` actions may be
offered in this release; an entry that offers anything else, or whose base URL or hosts break the rules, is refused
whole (logged, left out), so a bad edit can only remove a connector, never widen one. A missing file is an empty
catalog; an unreadable one is too (logged).
"""
import json
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

from . import outbound
from .policy import Effect

log = logging.getLogger("uacc.catalog")

ID = re.compile(r"[a-z0-9-]{2,30}")
HEADER = re.compile(r"[A-Za-z0-9-]{1,60}")
AUTH_KINDS = frozenset({"api_key"})
MAX_DAILY_CAP = 10000

# The catalog the app loaded at start (main.lifespan); the orchestrator's connect_service reads it, routes use app.state.catalog.
CURRENT: dict[str, dict] = {}


def _text(entry: dict, key: str, limit: int = 300) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{key} must be a non-empty text of at most {limit} characters")
    return value.strip()


def _host(value) -> str:
    if not isinstance(value, str) or value != value.strip().lower() or outbound.ip_literal(value) is not None \
            or not outbound._HOSTNAME.fullmatch(value):
        raise ValueError(f"host {value!r} must be an exact lower-case DNS name")
    return value


def _base_url(value, hosts: list[str]) -> str:
    if not isinstance(value, str):
        raise ValueError("base_url must be text")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ValueError("base_url is not a URL") from None
    if parts.scheme != "https":
        raise ValueError("base_url must be https")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise ValueError("base_url must not carry a user name or password")
    if port is not None or parts.netloc.endswith(":"):
        raise ValueError("base_url must not name a port (443 only)")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError("base_url must not carry a path, query or fragment")
    if parts.netloc != parts.hostname or parts.hostname not in hosts:
        raise ValueError("base_url's host must be one of the entry's hosts, exactly")
    return f"https://{parts.hostname}"


def _actions(value) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise ValueError("actions must be a non-empty list")
    effects = {e.value for e in Effect}
    out = []
    for a in value:
        if not isinstance(a, dict) or not isinstance(a.get("offered"), bool):
            raise ValueError("each action needs a name, an effect and offered true or false")
        name = _text(a, "name", 80)
        if a.get("effect") not in effects:
            raise ValueError(f"action {name!r} has an unknown effect")
        if a["offered"] and a["effect"] != Effect.READ:
            raise ValueError(f"action {name!r} is offered with effect {a['effect']!r}; only read actions may be offered")
        out.append({"name": name, "effect": a["effect"], "offered": a["offered"]})
    return out


def check_entry(entry) -> dict:
    """The entry, normalised, or ValueError naming the first rule it breaks."""
    if not isinstance(entry, dict):
        raise ValueError("an entry must be an object")
    cid = entry.get("id")
    if not isinstance(cid, str) or not ID.fullmatch(cid):
        raise ValueError("id must be 2-30 lower-case letters, digits or hyphens")
    hosts = entry.get("hosts")
    if not isinstance(hosts, list) or not hosts:
        raise ValueError("hosts must be a non-empty list")
    hosts = [_host(h) for h in hosts]
    if entry.get("auth") not in AUTH_KINDS:
        raise ValueError("auth must be api_key")
    header = entry.get("key_header")
    if not isinstance(header, str) or not HEADER.fullmatch(header):
        raise ValueError("key_header must be a header name")
    cap = entry.get("daily_cap")
    if not isinstance(cap, int) or isinstance(cap, bool) or not 1 <= cap <= MAX_DAILY_CAP:
        raise ValueError(f"daily_cap must be a whole number from 1 to {MAX_DAILY_CAP}")
    return {"id": cid, "name": _text(entry, "name", 60), "runs_it": _text(entry, "runs_it"),
            "reads": _text(entry, "reads"), "base_url": _base_url(entry.get("base_url"), hosts),
            "hosts": hosts, "auth": entry["auth"], "key_header": header.lower(), "daily_cap": cap,
            "actions": _actions(entry.get("actions"))}


def load(path: Path) -> dict[str, dict]:
    """id -> checked entry. A refused entry is logged and left out; a missing file is an empty catalog."""
    path = Path(path)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        log.error("connector catalog %s cannot be read (%s); no connectors are offered", path, type(exc).__name__)
        return {}
    entries = raw.get("connectors") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        log.error("connector catalog %s has no connectors list; no connectors are offered", path)
        return {}
    out: dict[str, dict] = {}
    for i, entry in enumerate(entries):
        try:
            checked = check_entry(entry)
        except ValueError as exc:
            log.error("connector catalog entry %d refused: %s", i, exc)
            continue
        if checked["id"] in out:
            log.error("connector catalog entry %d refused: id %s is listed twice", i, checked["id"])
            continue
        out[checked["id"]] = checked
    return out


def all_hosts(entries: dict[str, dict]) -> tuple[str, ...]:
    """Every host the catalog lists: the only names the catalog client (outbound.client public_hosts) reaches."""
    return tuple(sorted({h for e in entries.values() for h in e["hosts"]}))
