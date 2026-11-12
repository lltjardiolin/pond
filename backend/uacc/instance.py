"""Instance settings: what makes one Pond install yours (the owner's name, the time zone, the agents' bridge name,
your company's own names and the default channels).

They live in the "instance" block of the integrations file (UACC_INTEGRATIONS_FILE, default
config/integrations.json, which is gitignored; config/integrations.example.json shows every field). Every field is
optional; a missing file or block gives the neutral defaults below. Read once per process: restart after a change.
"""
import json
import logging
import re
from dataclasses import dataclass
from datetime import timedelta, timezone
from functools import lru_cache

from .config import get_settings

log = logging.getLogger("uacc.instance")
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}$")
LANG_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}$")


@dataclass(frozen=True)
class Instance:
    owner_name: str = "Owner"           # how the orchestrator, Chat and agent messages name the person the agents work for
    orchestrator_name: str = "Orchestrator"  # your orchestrator's name; its Chat tag and connector tool derive from it
    utc_offset_minutes: int = 0         # the wall clock every schedule and every shown time uses (fixed offset)
    timezone_label: str = "UTC"         # said next to times in prompts and tool descriptions ("09:00 UTC")
    bridge_name: str = "pond"           # the MCP server name the Claude/ChatGPT CLIs see (mcp__<bridge>__<tool>)
    connector_scope: str = "pond"       # the OAuth scope of the Claude/ChatGPT connector's tokens
    internal_names: tuple[str, ...] = ()  # your company's own names: never read as an outside person or recipient
    channels: tuple[dict, ...] | None = None  # [{slug, title, integration?}]; None: one per agent environment
    orchestrator_notes: str = ""        # extra standing guidance appended to the orchestrator's system prompt
    voice_lang: str = "en-US"           # BCP 47 language of the browser's speech recognition (voice input)

    @property
    def tz(self) -> timezone:
        return timezone(timedelta(minutes=self.utc_offset_minutes))


def _clean(block: dict) -> Instance:
    out = {}
    if isinstance(block.get("owner_name"), str) and 0 < len(block["owner_name"].strip()) <= 60:
        out["owner_name"] = block["owner_name"].strip()
    name = block.get("orchestrator_name")
    if isinstance(name, str) and 0 < len(name.strip()) <= 40 and _slug(name):
        out["orchestrator_name"] = name.strip()
    off = block.get("utc_offset_minutes")
    if isinstance(off, int) and not isinstance(off, bool) and -720 <= off <= 840:
        out["utc_offset_minutes"] = off
    if isinstance(block.get("timezone_label"), str) and 0 < len(block["timezone_label"].strip()) <= 40:
        out["timezone_label"] = block["timezone_label"].strip()
    for key in ("bridge_name", "connector_scope"):
        if isinstance(block.get(key), str) and NAME_RE.match(block[key]):
            out[key] = block[key]
    names = block.get("internal_names")
    if isinstance(names, list):
        out["internal_names"] = tuple(n.strip() for n in names if isinstance(n, str) and n.strip())
    chans = block.get("channels")
    if isinstance(chans, list):
        out["channels"] = tuple({"slug": c["slug"], "title": c.get("title") or c["slug"],
                                 "integration": c.get("integration")}
                                for c in chans if isinstance(c, dict) and isinstance(c.get("slug"), str))
    if isinstance(block.get("voice_lang"), str) and LANG_RE.match(block["voice_lang"]):
        out["voice_lang"] = block["voice_lang"]
    notes = block.get("orchestrator_notes")
    if isinstance(notes, str):
        out["orchestrator_notes"] = notes.strip()
    return Instance(**out)


def _slug(name: str) -> str:
    """'Chief of Staff' -> 'chief-of-staff' (letters and digits, dashes between; must start with a letter)."""
    s = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")[:30].strip("-")
    return s if s[:1].isalpha() else ""


def load(path) -> Instance:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return Instance()
    except (OSError, ValueError) as exc:
        log.warning("instance settings unreadable (%s); using the defaults", exc)
        return Instance()
    block = data.get("instance") if isinstance(data, dict) else None
    return _clean(block) if isinstance(block, dict) else Instance()


@lru_cache
def get() -> Instance:
    return load(get_settings().integrations_file)


@lru_cache
def integrations() -> tuple[dict, ...]:
    """The configured integrations (for wording only, e.g. the OpenClaw environment's name in a notification)."""
    try:
        return tuple(json.loads(get_settings().integrations_file.read_text()).get("integrations") or ())
    except (OSError, ValueError, AttributeError):
        return ()


def openclaw_names() -> tuple[str, str]:
    """(environment display name, main agent display name) of the first OpenClaw integration, for notifications."""
    for i in integrations():
        if i.get("runtime_kind") == "openclaw":
            main = next((p for p in i.get("profiles") or () if p.get("key") == i.get("main_profile")), None)
            return i.get("display_name") or "OpenClaw", (main or {}).get("display_name") or "the main agent"
    return "OpenClaw", "the main agent"


def owner() -> str:
    return get().owner_name


def owner_title() -> str:
    """The owner's name at the start of a sentence ("Owner", "Sam")."""
    name = get().owner_name
    return name[:1].upper() + name[1:]


def orchestrator() -> str:
    """The orchestrator's name as shown and as prompts say it ("Orchestrator", or your own name for it)."""
    return get().orchestrator_name


def orchestrator_tag() -> str:
    """The Chat handle that asks the orchestrator: @<tag>, the name's slug ("orchestrator" by default)."""
    return _slug(get().orchestrator_name) or "orchestrator"


def orchestrator_tool() -> str:
    """The connector's MCP tool id for a question to the orchestrator: ask_<tag with underscores>."""
    return "ask_" + orchestrator_tag().replace("-", "_")
