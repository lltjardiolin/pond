"""Runtime settings. Everything comes from UACC_* environment variables or a .env file."""
import logging
import os
import re
from functools import lru_cache
from pathlib import Path

from psycopg.conninfo import make_conninfo
from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger("uacc.config")

ROOT = Path(__file__).resolve().parents[2]
# Production (dedicated `uacc` user) keeps config and secrets outside the code tree, e.g. /etc/uacc and /var/lib/uacc.
ENV_FILE = Path(os.environ.get("UACC_ENV_FILE", ROOT / ".env"))
SECRETS_DIR = Path(os.environ.get("UACC_SECRETS_DIR", ROOT / ".secrets"))
# Release 3.6.2 Task 3: public_url must be a plain https origin, https://<host>[:port] with an optional trailing "/".
# The host is DNS labels (letters, digits, inner hyphens) separated by dots: no "=", "_", spaces, userinfo, path, query
# or fragment. A joined env line ("...comUACC_PUSH_ENABLED=true", 15 Nov 2026) fails this. Unset (empty, the default):
# no public host, so the Claude / ChatGPT connector and public webhook replies are off until you set UACC_PUBLIC_URL.
PUBLIC_URL_DEFAULT = ""
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_PUBLIC_ORIGIN = re.compile(rf"https://{_LABEL}(?:\.{_LABEL})*(?::(\d{{1,5}}))?/?")


def public_url_problem(value: str) -> str | None:
    """Why value is not a plain https origin, or None when it is."""
    m = _PUBLIC_ORIGIN.fullmatch(value)
    if m is None or (m.group(1) is not None and not 0 < int(m.group(1)) <= 65535):
        return "is not a plain https origin"
    return None


def _node_bin() -> Path:
    """UACC_NODE_BIN, else the newest nvm Node 24 that has openclaw (a fixed path broke on each Node patch bump)."""
    if os.environ.get("UACC_NODE_BIN"):
        return Path(os.environ["UACC_NODE_BIN"])
    found = sorted((p.parent for p in (Path.home() / ".nvm/versions/node").glob("v24.*/bin/openclaw")),
                   key=lambda b: tuple(int(x) for x in b.parent.name[1:].split(".") if x.isdigit()))
    return found[-1] if found else Path.home() / ".nvm/versions/node/v24.22.1/bin"


NODE_BIN = _node_bin()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="UACC_", env_file=ENV_FILE, extra="ignore", populate_by_name=True)

    database_url: str = "postgresql://uacc@127.0.0.1:5435/uacc"
    database_password_file: Path = SECRETS_DIR / "pg_password"
    # Owner credentials for migrations and admin tasks only (uacc-admin); the running app uses database_url.
    database_admin_url: str = "postgresql://uacc@127.0.0.1:5435/uacc"
    database_admin_password_file: Path = SECRETS_DIR / "pg_password"
    integrations_file: Path = ROOT / "config" / "integrations.json"
    # Release 3.4 Task 7: the curated connector catalog (uacc.catalog); a missing file offers no connectors.
    connectors_path: Path = ROOT / "config" / "connectors.json"
    # Where the app writes per-person connector keys (<secrets_dir>/connectors/<id>-<user>.vault, uacc.connect).
    secrets_dir: Path = SECRETS_DIR
    # Release 3.3: base URLs must be localhost or a name in this tailnet (`<host>.<suffix>`, registry.base_url_problem);
    # never "any .ts.net", since other tailnets' Funnel names resolve publicly. Empty (the default): localhost and
    # loopback/tailnet IP literals only; set UACC_TAILNET_SUFFIX to your tailnet's MagicDNS suffix.
    tailnet_suffix: str = ""
    # Release 3.3 Task 9: the only hosts outside the tailnet a `webhook` agent's URL may name, matched exactly (no
    # wildcards); each must resolve only to public addresses, checked at every connection (uacc.outbound).
    webhook_hosts: list[str] = []

    # WebAuthn relying party. rp_id is the bare hostname; origin includes scheme and port.
    rp_id: str = "localhost"
    rp_name: str = "Pond"
    origin: str = "http://localhost:9140"

    session_ttl_hours: int = 8
    challenge_ttl_seconds: int = 300
    cookie_secure: bool = False

    # Host guardrails (08_resource_and_capacity_report.md).
    connector_timeout_seconds: float = 20.0
    probe_interval_seconds: int = 60
    workers_enabled: bool = True
    # Production runs migrations via `uacc-admin migrate` (owner role) and the app as least-privilege uacc_app.
    migrate_on_start: bool = True

    # Release 2 connector (Claude / ChatGPT). public_url is the public host's origin; the MCP resource is
    # {public_url}/mcp. Redirect URIs are matched exactly, at registration and again at authorize. The claude.ai
    # callback is verified against a live registration (2026-11-09). The claude.com and chatgpt.com values
    # are NOT verified against the providers' docs; if one is wrong, that client's registration fails closed.
    public_url: str = PUBLIC_URL_DEFAULT
    connector_enabled: bool = False
    connector_redirect_uris: list[str] = [
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
        "https://chatgpt.com/connector_platform_oauth_redirect",
    ]

    # Release 2.1 Chat tab. codex_bin: the Codex CLI (production: the uacc user's own install). ChatGPT gets the
    # read-only tools only once the lock-down probe (uacc.codex_probe) passes on the production box;
    # until then it is talk only. The model lists are fallbacks for when a sign-in reports none.
    # codex_tools_version: the Codex version the probe passed on; any other version runs ChatGPT talk only.
    # ~/.local/bin/codex self-updates, so production points codex_bin at a pinned, read-only copy.
    codex_bin: Path = Path.home() / ".local/bin/codex"
    codex_tools_version: str = "0.164.0"
    chat_chatgpt_tools: bool = False
    chat_models_chatgpt: list[str] = ["gpt-6.1-sol", "gpt-6-astra", "gpt-5.6-terra"]  # the probed ones
    # Release 3.1 (spec 15.1): images attached in Chat go to the model through each CLI's own image input. ChatGPT
    # (`codex exec -i`) only after `python -m uacc.codex_probe --image` passes on the production box, and only on
    # codex_tools_version; Claude (a stream-json image block, `--tools ""` kept) only after
    # `python -m uacc.claude_probe --user <uuid> --image` passes there (fix round 1, I-1). An engine with images off
    # gets the text note "image attached: <name>, <w>×<h>; this engine cannot view images".
    # Release 3.1 Task 9 fix 1: chat_chatgpt_tools, chat_chatgpt_images and chat_claude_images each count only with
    # the probe's own recorded PASS for the exact CLI build that runs now and the current chat tool set
    # (codex_engine.PROBE_RECORD "chat" / "chat_image", claude_code.IMAGE_PROBE_RECORD); see probe_records.
    chat_chatgpt_images: bool = False
    chat_claude_images: bool = False
    # Release 3.1 (spec 15.5): ChatGPT as the orchestrator's engine (provider kind chatgpt_subscription). Offered only when this
    # is on, the installed Codex is codex_tools_version, and `python -m uacc.codex_probe --toolset orchestrator` recorded a
    # PASS for every orchestrator tool set on that exact binary (codex_engine.PROBE_RECORD), and ChatGPT is signed in.
    # Otherwise the orchestrator runs on Claude, with a notice.
    # UACC_ORCHESTRATOR_CHATGPT_ENABLED; UACC_LOKI_CHATGPT_ENABLED is its earlier name, still read.
    orchestrator_chatgpt_enabled: bool = Field(
        False, validation_alias=AliasChoices("UACC_ORCHESTRATOR_CHATGPT_ENABLED", "UACC_LOKI_CHATGPT_ENABLED",
                                             "orchestrator_chatgpt_enabled"))

    # Release 3 phone push (Web Push, RFC 8291/8292 over cryptography + httpx; uacc.push). Off until the
    # environment turns it on. push_subject is the VAPID contact the push services see (an https URL or mailto:).
    # push_hosts: the only push services a subscription endpoint may point at ("*." = any subdomain), so a
    # browser-supplied endpoint can never make the server POST somewhere else.
    push_enabled: bool = False
    push_subject: str = ""  # empty: public_url

    def vapid_subject(self) -> str:
        return self.push_subject or self.public_url

    push_hosts: list[str] = [
        "fcm.googleapis.com",                  # Chrome / Android
        "updates.push.services.mozilla.com",   # Firefox
        "web.push.apple.com",                  # Safari / iOS Home Screen apps
        "*.notify.windows.com",                # Edge
    ]
    push_batch_seconds: int = 120  # one push per batch: events are collected this long
    push_ttl_seconds: int = 12 * 3600  # how long a push service keeps an undelivered push

    # Release 3 email (uacc.mail): IMAP/SMTP accounts with app passwords. Off until the environment turns it on;
    # while off, the sync job does nothing and the Mail routes say so (409 for anything that connects).
    email_enabled: bool = False
    mail_sync_seconds: int = 600  # INBOX + Sent, last 14 days, every 10 minutes

    # Release 3 automations (uacc.daily_runs): the 07:00 morning plan and 18:00 evening report. Off until the
    # environment turns them on (UACC_AUTOMATIONS_ENABLED=true); each can also be paused per person in Settings.
    automations_enabled: bool = False

    # Release 3.2a (spec 19): the per-person memory vault (uacc.memvault) and Graphify's output. Production:
    # /var/lib/uacc/vault (UACC_SECRETS_DIR=/var/lib/uacc; uacc:uacc-graph 0750, notes 0640) and /var/lib/uacc-graph
    # (the graph job's StateDirectory, owned by its own user uacc-graph, group-readable by the app).
    # graphify: the pinned install (/opt/uacc/graphify/<version>); unset = the baseline graph only. graph_schema: the
    # graph.json schema_version the import accepts. The app never runs Graphify (its own unit does, Task 3).
    # Release 3.9: the pond-sandbox helper's socket (root-run, socket-activated); missing = "Sandbox not set up yet"
    sandbox_socket: Path = Path("/run/pond-sandbox/pond-sandbox.sock")
    # Release 3.10: skill packs a deploy step fetches (not in git), read with skills_builtin/ (uacc.shipped_skills)
    shipped_skills_dir: Path = Path("/var/lib/uacc/skills-shipped")
    vault_dir: Path = SECRETS_DIR / "vault"
    graph_dir: Path = Path("/var/lib/uacc-graph")
    graphify: Path | None = None
    graph_schema: str | None = None
    # Load limits of the graph unit (Ollama may be shared with other work): shown in Settings; the unit's own
    # Environment= carries the same values and its script enforces them. Model: the server's own Ollama.
    # graph_nightly_hour: the local hour (instance utc_offset_minutes) of the nightly run, at :30; the unit's
    # UACC_GRAPH_NIGHTLY_HOUR and UACC_UTC_OFFSET_MINUTES must say the same.
    graph_model: str = "qwen3:4b"
    graph_notes_per_run: int = 200
    graph_runs_per_day: int = 3
    graph_nightly_hour: int = Field(3, ge=0, le=23)

    def dsn(self) -> str:
        """Database DSN with the password read from its file, never from the environment."""
        if self.database_password_file.exists():
            password = self.database_password_file.read_text().strip()
            return make_conninfo(self.database_url, password=password)
        return self.database_url

    @field_validator("public_url", mode="after")
    @classmethod
    def _plain_public_url(cls, value: str) -> str:
        """Release 3.6.2 Task 3: empty (or only spaces) means unset. A malformed value does not stop the app (it is a
        public-only setting): one ERROR line (at most the first 60 characters of the value) and it is left unset. A
        trailing "/" is trimmed."""
        value = value.strip()
        if not value:
            return PUBLIC_URL_DEFAULT
        if problem := public_url_problem(value):
            log.error('UACC_PUBLIC_URL %s ("%s"); the public URL is left unset', problem, value[:60])
            return PUBLIC_URL_DEFAULT
        return value.rstrip("/")

    @model_validator(mode="after")
    def _connector_needs_public_url(self):
        """The connector lives on the public host: with UACC_PUBLIC_URL unset it stays off (one ERROR line)."""
        if self.connector_enabled and not self.public_url:
            log.error("UACC_CONNECTOR_ENABLED is set but UACC_PUBLIC_URL is not; the connector stays off")
            self.connector_enabled = False
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
