"""Integration registry: config file -> database rows -> validated connector Targets.

Base URLs come only from the owner-controlled config file, never from requests (SSRF control, PRD 22.3), and must
be localhost or this tailnet (Release 3.3, base_url_problem): checked when the config is loaded and again, by the
addresses the name resolves to, before every probe.
"""
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpcore
import httpx

from psycopg_pool import AsyncConnectionPool

from . import outbound, policy
from .connectors import webhook as webhook_conn
from .connectors.base import ConnectorError, ContractMismatch, NotFound, Target, UnsupportedCapability
from .connectors.hermes import CONNECTOR_VERSION, HermesConnector
from .connectors.webhook import WebhookConnector, WebhookTarget
from .outbound import LOOPBACK_V4, LOOPBACK_V6, TAILNET_V4, TAILNET_V6, address_allowed  # noqa: F401 (re-exported)

log = logging.getLogger(__name__)

POND = "pond"  # Release 3.9: the synthetic integration whose main agents are the agents that live in Pond
POND_VERSION = "pond-1"
ROLES = ("planner",)  # the integration-level `role`: absent, or the one weekly planner (the planner)
WEBHOOK_ONLINE_FOR = timedelta(hours=24)  # without a health_url: online after a 2xx POST this recent


def _url_shape_problem(url) -> tuple[str | None, object]:
    """The checks every configured URL gets before its host is looked at: (problem, urlsplit parts)."""
    if not isinstance(url, str) or not url:
        return "no URL", None
    if any(not 0x21 <= ord(c) <= 0x7E or c == "\\" for c in url):
        return "spaces, backslashes or non-ASCII characters", None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return "not a valid URL", None
    if "@" in parts.netloc:
        return "user info is not allowed", None
    if "#" in url:
        return "a fragment is not allowed", None
    if port is not None and not 1 <= port <= 65535:
        return "port out of range", None
    if not parts.hostname:
        return "no host", None
    return None, parts


def base_url_problem(url, tailnet_suffix: str) -> str | None:
    """Why a configured base URL is refused, or None when it is allowed: http(s), no userinfo, query or fragment,
    any port 1-65535, and a host that is `localhost`, a loopback or tailnet IP literal, or `<one label>.<suffix>`
    (this tailnet only, never any `.ts.net`: other tailnets' Funnel names resolve publicly)."""
    if not isinstance(url, str) or not url:
        return "no base URL"
    problem, parts = _url_shape_problem(url)
    if problem:
        return problem
    if parts.scheme not in ("http", "https"):
        return "scheme must be http or https"
    if "?" in url:
        return "query and fragment are not allowed"
    host = parts.hostname
    if outbound.agent_host(host, tailnet_suffix):
        return None
    if outbound.ip_literal(host) is not None:  # dotted/colon forms only: decimal or octal hosts are names here
        return "address is not loopback or tailnet"
    suffix = (tailnet_suffix or "").lower().strip(".")
    return f"host is not localhost or a name in the tailnet {suffix or '(none set)'}"


def webhook_url_problem(url, tailnet_suffix: str, allowed_hosts) -> str | None:
    """Why a webhook URL is refused, or None: https only, no userinfo or fragment (a path and query are kept as
    configured), and a host that is either an agent host (base_url_problem's rule: localhost or this tailnet) or a DNS
    name listed exactly in UACC_WEBHOOK_HOSTS, on port 443 unless the entry names its port ("host:port"). A listed host must also resolve only to public addresses: the
    transport (outbound) checks that at every connection, not only here."""
    problem, parts = _url_shape_problem(url)
    if problem:
        return problem
    if parts.scheme != "https":
        return "a webhook URL must be https"
    host = parts.hostname
    port = parts.port or 443
    if outbound.agent_host(host, tailnet_suffix) or outbound.listed_host(host, allowed_hosts, port):
        return None
    listed = {str(h).strip().lower() for h in allowed_hosts or ()}
    if (host or "").lower() in listed or any(e.startswith(f"{(host or '').lower()}:") for e in listed):
        return (f"port {port} is not allowed for {host}: UACC_WEBHOOK_HOSTS lists it for another port "
                f"(list {host}:{port}, or {host} alone for 443)")
    return f"host {host} is not in this tailnet and not listed in UACC_WEBHOOK_HOSTS"


def webhook_config_problem(i: dict, tailnet_suffix: str, allowed_hosts) -> str | None:
    """Why a `runtime_kind: webhook` entry is refused, or None. One profile (the main agent) with its outbound secret
    (the HMAC key, or the Bearer token with `auth: "bearer"`); the `webhook` block's keys and values as
    webhook.KEYS/DEFAULTS describe; no base_url (the address is webhook.url) and never status_only."""
    w = i.get("webhook")
    if not isinstance(w, dict):
        return "a webhook integration needs a webhook block"
    if unknown := set(w) - webhook_conn.KEYS:
        return f"unknown webhook keys: {', '.join(sorted(unknown))}"
    if "base_url" in i:
        return "a webhook integration takes its address from webhook.url, not base_url"
    if i.get("status_only"):
        return "a webhook integration cannot be status_only"
    profiles = i.get("profiles") or []
    if len(profiles) != 1 or profiles[0].get("key") != i.get("main_profile") or profiles[0].get("base_url"):
        return "a webhook integration has exactly one profile, its main_profile, with no base_url"
    if not profiles[0].get("secret_ref"):
        return "the webhook profile needs a secret_ref (the outbound signing secret)"
    if problem := webhook_url_problem(w.get("url"), tailnet_suffix, allowed_hosts):
        return f"webhook.url: {problem}"
    if w.get("health_url") is not None and (
            problem := webhook_url_problem(w["health_url"], tailnet_suffix, allowed_hosts)):
        return f"webhook.health_url: {problem}"
    if w.get("auth") == "bearer" and w.get("health_url") is not None \
            and _host_key(w["health_url"]) != _host_key(w["url"]):
        return "with a bearer token, health_url must be on the same host as url"
    header = w.get("signature_header", webhook_conn.DEFAULTS["signature_header"])
    if not isinstance(header, str) or not webhook_conn._HEADER_NAME.fullmatch(header) \
            or header.lower() in webhook_conn.RESERVED_HEADERS:
        return "webhook.signature_header is not an allowed header name"
    prefix = w.get("signature_prefix", webhook_conn.DEFAULTS["signature_prefix"])
    if not isinstance(prefix, str) or len(prefix) > 32 or not webhook_conn._printable(prefix):
        return "webhook.signature_prefix must be printable text up to 32 characters"
    if problem := webhook_conn.headers_problem(w.get("extra_headers", {})):
        return f"webhook.{problem}"
    auth = w.get("auth", webhook_conn.DEFAULTS["auth"])
    if not isinstance(auth, str) or auth not in webhook_conn.AUTH_MODES:
        return f"webhook.auth must be one of {', '.join(webhook_conn.AUTH_MODES)}"
    if auth == "bearer" and any(h.lower() == "authorization" for h in w.get("extra_headers", {})):
        return "webhook.extra_headers cannot set Authorization when webhook.auth is bearer (Pond sends it)"
    if any(h.lower() == header.lower() for h in w.get("extra_headers", {})):
        return "webhook.extra_headers repeats the signature header"
    if problem := webhook_conn.template_problem(w.get("body", webhook_conn.DEFAULT_BODY)):
        return f"webhook.{problem}"
    if not isinstance(w.get("reply_public", False), bool):
        return "webhook.reply_public must be true or false"
    if w.get("reply_field") is not None and (not isinstance(w["reply_field"], str)
                                             or not webhook_conn._FIELD.fullmatch(w["reply_field"])):
        return "webhook.reply_field must be a field name or a dotted path (output.text)"
    return None


def _host_key(url: str) -> tuple:
    """scheme, host and port of a checked URL: a bearer token goes only to the one host its webhook.url names."""
    parts = urlsplit(url)
    return parts.scheme.lower(), (parts.hostname or "").lower(), parts.port or 443


def webhook_config_hash(i: dict) -> str:
    """The fingerprint of an integration's webhook block (with defaults filled in): Task 10's Test connection stores
    it when the round trip passes, and the contract is `ok` only while the block is unchanged. `auth` counts only when
    it is not the default "hmac", so an entry from before Release 3.6.1 keeps the fingerprint its pass was stored with,
    while any change to bearer (or back) voids the pass."""
    w = {**webhook_conn.DEFAULTS, "body": webhook_conn.DEFAULT_BODY, **(i.get("webhook") or {})}
    if w.get("auth") == webhook_conn.DEFAULTS["auth"]:
        del w["auth"]
    return hashlib.sha256(json.dumps(w, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _origin(url: str) -> str:
    """scheme://host[:port] of a URL: what the integrations row shows for a webhook (a path may hold a token)."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def load_config(path, *, tailnet_suffix: str, webhook_hosts=()) -> list[dict]:
    """The config file's integrations, without any whose base URL (or main profile's base URL) breaks the rule; a
    side profile with a refused base URL is dropped alone, and a bad or second `role: planner` is dropped from its
    entry (the integration itself still loads). A `webhook` entry is checked by webhook_config_problem instead and
    gets base_url = its webhook URL's origin (for the integrations row) and pinned_version = the connector's.
    Every refusal is logged as an error."""
    out, planner = [], None
    for i in json.loads(path.read_text())["integrations"]:
        iid = i.get("id")
        if i.get("runtime_kind") == "webhook":
            if problem := webhook_config_problem(i, tailnet_suffix, webhook_hosts):
                log.error("integration %s refused: %s", iid, problem)
                continue
            i = {**i, "base_url": _origin(i["webhook"]["url"]),
                 "pinned_version": i.get("pinned_version") or webhook_conn.CONNECTOR_VERSION,
                 "use_profile_prefix": False}
        elif problem := base_url_problem(i.get("base_url"), tailnet_suffix):
            log.error("integration %s refused: %s", iid, problem)
            continue
        profiles, main_refused = [], False
        for p in i.get("profiles", []):
            if p.get("base_url") and (problem := base_url_problem(p["base_url"], tailnet_suffix)):
                log.error("integration %s refused: %s", iid, f"profile {p.get('key')}: {problem}")
                main_refused = main_refused or p.get("key") == i.get("main_profile")
                continue
            profiles.append(p)
        if main_refused:
            log.error("integration %s refused: %s", iid, "its main profile's base URL is refused")
            continue
        i = {**i, "profiles": profiles}
        if "role" in i:
            role = i.pop("role")
            if role not in ROLES:
                log.error("integration %s: role %r dropped: the only role is \"planner\"", iid, role)
            elif planner is not None:
                log.error("integration %s: role planner dropped: %s is already the planner", iid, planner)
            elif not i.get("main_profile"):
                log.error("integration %s: role planner dropped: it has no main_profile", iid)
            else:
                i["role"], planner = role, iid
        out.append(i)
    return out


async def sync_config(pool: AsyncConnectionPool, integrations: list[dict]) -> None:
    """Upsert integrations and profiles from config. Never deletes: removed entries keep their history."""
    async with pool.connection() as conn, conn.transaction():
        for i in integrations:
            await conn.execute(
                """insert into integrations (id, runtime_kind, display_name, host, operator, base_url,
                                             pinned_version, connector_version, status_only, send_verified, main_profile)
                   values (%(id)s, %(runtime_kind)s, %(display_name)s, %(host)s, %(operator)s, %(base_url)s,
                           %(pinned_version)s, %(cv)s, %(status_only)s, %(send_verified)s, %(main_profile)s)
                   on conflict (id) do update set runtime_kind = excluded.runtime_kind, status_only = excluded.status_only, send_verified = excluded.send_verified, main_profile = excluded.main_profile,
                       display_name = excluded.display_name, host = excluded.host, operator = excluded.operator,
                       base_url = excluded.base_url, pinned_version = excluded.pinned_version,
                       connector_version = excluded.connector_version""",
                {**i, "cv": webhook_conn.CONNECTOR_VERSION if i["runtime_kind"] == "webhook" else CONNECTOR_VERSION,
                 "status_only": i.get("status_only", False),
                 "send_verified": i.get("send_verified", False),
                 "main_profile": i.get("main_profile")},
            )
            for p in i["profiles"]:
                await conn.execute(
                    """insert into profiles (integration_id, profile_key, display_name, role_summary, secret_ref)
                       values (%s, %s, %s, %s, %s)
                       on conflict (integration_id, profile_key) do update set
                           display_name = excluded.display_name, role_summary = excluded.role_summary,
                           secret_ref = excluded.secret_ref""",
                    (i["id"], p["key"], p["display_name"], p.get("role"), p.get("secret_ref")),
                )
    from . import memvault  # memvault imports channels, which imports this module
    await memvault.hook_stubs(pool)  # Release 3.2a: agent stubs in each vault follow the registry (never raises)


def lock_key(iid: str, pkey: str) -> str:
    """The text of an agent's advisory lock (hashtext), shared by _open_gates, card approval and Ask for status: the
    integration id (one main agent each), or `pond:<agent id>` for a Pond agent (one lock per agent, R1)."""
    return f"{POND}:{pkey}" if iid == POND else iid


KEYED_KINDS = ("openclaw", POND)  # work keeps a session key agent:main:uacc-<task id>, not a native session id


def mode_for(runtime_kind: str | None, session_id=None) -> str:
    """The message_commands mode for work sent to an agent of this runtime (Registry.dispatch_mode by kind, for
    callers holding an integrations row rather than the registry)."""
    if runtime_kind == "openclaw":
        return "openclaw_cli"
    if runtime_kind == POND:
        return POND
    return "session" if session_id else "new_session"


def task_session_key(runtime_kind: str | None, task_id) -> str | None:
    """A keyed agent's (OpenClaw, Pond) session key for a new task's own conversation; None for the others."""
    return f"agent:main:uacc-{task_id}" if runtime_kind in KEYED_KINDS else None


class Registry:
    def __init__(self, integrations: list[dict]):
        self._by_id = {i["id"]: i for i in integrations}

    def set_pond(self, rows: list[dict]) -> None:
        """Release 3.9: the agents that live in Pond become the profiles of the `pond` entry, each a main agent
        (`rows`: {id, name, status, description}; archived ones are left out). Called by pond_agents.refresh."""
        profiles = [{"key": str(r["id"]), "display_name": r["name"], "role": r.get("description"),
                     "status": r["status"]} for r in rows if r["status"] != "archived"]
        self._by_id[POND] = {"id": POND, "runtime_kind": POND, "display_name": "Pond", "profiles": profiles,
                             "main_profile": None, "send_verified": True, "status_only": False,
                             "pinned_version": POND_VERSION}

    def _pond_profile(self, pkey) -> dict | None:
        i = self._by_id.get(POND)
        return next((p for p in i["profiles"] if p["key"] == str(pkey)), None) if i else None

    def pond_status(self, pkey) -> str | None:
        """A live Pond agent's status ("active" or "paused"); None for an archived or unknown one."""
        p = self._pond_profile(pkey)
        return p["status"] if p else None

    def is_main(self, iid: str | None, pkey: str | None) -> bool:
        """Whether (iid, pkey) is a main agent: the integration's main profile, or a live Pond agent."""
        if iid == POND:
            return self._pond_profile(pkey) is not None
        return iid is not None and self.main_targets().get(iid) == pkey

    def keyed(self, iid: str | None) -> bool:
        """Whether work for this integration keeps a session key (agent:main:uacc-<task id>) instead of a native
        session id: OpenClaw and Pond agents."""
        return self.runtime_kind(iid) in KEYED_KINDS

    def dispatch_mode(self, iid: str | None, session_id) -> str:
        """The message_commands mode for work sent to this integration."""
        return mode_for(self.runtime_kind(iid), session_id)

    def integration_ids(self) -> list[str]:
        return list(self._by_id)

    def target(self, integration_id: str, profile_key: str) -> Target:
        i = self._by_id.get(integration_id)
        if not i:
            raise NotFound("unknown integration")
        if i.get("status_only") or i["runtime_kind"] not in ("hermes", "webhook"):
            raise UnsupportedCapability("status-only environment")
        p = next((p for p in i["profiles"] if p["key"] == profile_key), None)
        if not p:
            raise NotFound("unknown profile")
        if i["runtime_kind"] == "webhook":
            w = i["webhook"]
            return WebhookTarget(
                integration_id=integration_id, profile_key=profile_key, agent=p["display_name"], url=w["url"],
                secret_ref=p.get("secret_ref"), reply_secret_ref=p.get("reply_secret_ref"),
                signature_header=w.get("signature_header", webhook_conn.DEFAULTS["signature_header"]),
                signature_prefix=w.get("signature_prefix", webhook_conn.DEFAULTS["signature_prefix"]),
                body=w.get("body", webhook_conn.DEFAULT_BODY), extra_headers=dict(w.get("extra_headers", {})),
                health_url=w.get("health_url"), reply_public=bool(w.get("reply_public", False)),
                reply_field=w.get("reply_field"), auth=w.get("auth", webhook_conn.DEFAULTS["auth"]))
        return Target(
            integration_id=integration_id,
            profile_key=profile_key,
            base_url=p.get("base_url") or i["base_url"],
            use_profile_prefix=i["use_profile_prefix"] and "base_url" not in p,
            secret_ref=p.get("secret_ref"),
        )

    def pinned_version(self, integration_id: str) -> str:
        return self._by_id[integration_id]["pinned_version"]

    def integration(self, integration_id: str) -> dict:
        return self._by_id[integration_id]

    def runtime_kind(self, integration_id: str | None) -> str | None:
        """hermes, openclaw, webhook or pond; None for an integration that is not (or no longer) registered."""
        if not integration_id or integration_id not in self._by_id:
            return None
        return self.integration(integration_id)["runtime_kind"]  # the one read keyed and dispatch_mode share

    def reply_public(self) -> bool:
        """Whether any webhook agent takes its replies on the public host (`webhook.reply_public`): only then does the
        public host serve the reply path (connector.PublicHostGuard)."""
        return any(i["runtime_kind"] == "webhook" and (i.get("webhook") or {}).get("reply_public") is True
                   for i in self._by_id.values())

    def planner(self) -> tuple[str, str] | None:
        """(integration_id, main profile) of the one integration with `role: planner` (the planner), or None."""
        return next(((i["id"], i["main_profile"]) for i in self._by_id.values()
                     if i.get("role") == "planner" and i.get("main_profile")), None)

    def main_targets(self) -> dict[str, str]:
        """integration_id -> main profile key: the only agents the orchestrator may dispatch to."""
        return {i["id"]: i["main_profile"] for i in self._by_id.values() if i.get("main_profile")}

    def display_name(self, integration_id: str, profile_key: str) -> str:
        """The agent's display name ("Wren"), or the profile key when the integration or profile is not registered."""
        i = self._by_id.get(integration_id)
        p = next((p for p in i["profiles"] if p["key"] == profile_key), None) if i else None
        return p["display_name"] if p else profile_key

    def known_names(self) -> set[str]:
        """The company's own names (policy.COMPANY_NAMES plus every integration and profile display name): never an
        outside person and never an outside object of an action."""
        names = set(policy.COMPANY_NAMES)
        for i in self._by_id.values():
            if i["id"] != POND:  # "Pond" stays out on purpose (policy.COMPANY_NAMES); its agents' names count
                names.add(i["display_name"])
            names.update(p["display_name"] for p in i["profiles"])
        return names

    def main_agents(self, *, include_pond: bool = True) -> dict[str, tuple[str, str]]:
        """Lower-case main-agent display name -> (integration_id, profile_key), e.g. "atlas" -> ORBIT's default.
        Release 3.9: every live (active or paused) Pond agent is one too, unless include_pond is False."""
        out = {}
        for i in self._by_id.values():
            if i["id"] == POND:
                if include_pond:
                    out.update({p["display_name"].lower(): (POND, p["key"]) for p in i["profiles"]})
                continue
            p = next((p for p in i["profiles"] if p["key"] == i.get("main_profile")), None)
            if p:
                out[p["display_name"].lower()] = (i["id"], p["key"])
        return out


def endpoints_digest(caps: dict) -> str:
    return hashlib.sha256(json.dumps(caps["endpoints"], sort_keys=True).encode()).hexdigest()


async def _unreported_version_contract(registry, hermes, integration_id, target, observed) -> str:
    """Some builds (Docker images without version metadata) report "unknown". For those, the pinned
    contract is checked by the endpoint map's fingerprint instead of the version string."""
    expected = registry.integration(integration_id).get("unreported_version_endpoints_sha256")
    if observed != "unknown" or not expected:
        return "contract_mismatch"
    caps = await hermes.capabilities(target)
    return "ok" if endpoints_digest(caps) == expected else "contract_mismatch"


async def resolved_problem(url: str) -> str | None:
    """Before a probe's HTTP call: every address the base URL's host resolves to must be loopback or tailnet (a
    tailnet name pointed elsewhere is refused). None = go ahead. A name that does not resolve fails closed ("does not
    resolve"): the probe makes no call (Task 1 review M2). The connection itself is checked again by outbound."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    try:
        await outbound.checked_addresses(host, parts.port or (443 if parts.scheme == "https" else 80),
                                         address_allowed)
    except outbound.AddressRefused:
        log.error("base URL host %s resolves outside loopback and the tailnet", host)
        return "resolves outside loopback and the tailnet"
    except httpcore.ConnectError:
        return "does not resolve"
    return None


async def probe(pool: AsyncConnectionPool, registry: Registry, hermes: HermesConnector, integration_id: str) -> dict:
    """Health + version pin + per-profile capability check. Connectivity is stored, never inferred."""
    if registry.runtime_kind(integration_id) == POND:  # Release 3.9: Pond's own agents; nothing to call
        return {"integration_id": integration_id, "connectivity": "online", "pond": True}
    now = datetime.now(UTC)
    if registry.integration(integration_id).get("status_only"):
        return await _probe_status_only(pool, registry, hermes, integration_id, now)
    if registry.runtime_kind(integration_id) == "webhook":
        return await _probe_webhook(pool, registry, WebhookConnector(hermes._client), integration_id, now)
    main = registry.integration(integration_id).get("main_profile") or "default"
    default = registry.target(integration_id, main)
    connectivity, contract, observed, error_class = "online", "ok", None, None
    if problem := await resolved_problem(default.base_url):
        connectivity, contract = "offline", "unknown"
        error_class = "unreachable" if problem == "does not resolve" else "base_url_refused"
    else:
        try:
            health = await hermes.health(default)
            observed = health["version"]
            if observed != registry.pinned_version(integration_id):
                contract = await _unreported_version_contract(registry, hermes, integration_id, default, observed)
        except ContractMismatch:
            connectivity, contract, error_class = "degraded", "contract_mismatch", "contract_mismatch"
        except ConnectorError as exc:
            connectivity, contract, error_class = "offline", "unknown", exc.error_class

    async with pool.connection() as conn:
        await conn.execute(
            """update integrations set connectivity = %s, contract_state = %s, observed_version = coalesce(%s, observed_version),
                   last_attempt_at = %s, last_success_at = case when %s = 'online' then %s else last_success_at end,
                   last_error_class = %s where id = %s""",
            (connectivity, contract, observed, now, connectivity, now, error_class, integration_id),
        )
        # Only the main agent is managed; other profiles are left untouched (owner decision).
        profiles = await (await conn.execute(
            "select profile_key from profiles where integration_id = %s and profile_key = %s",
            (integration_id, main))).fetchall()

    results = {}
    for row in profiles:
        key = row["profile_key"]
        state, caps = connectivity, None
        if connectivity == "online":
            try:
                caps = await hermes.capabilities(registry.target(integration_id, key))
                state = "online"
            except ConnectorError as exc:
                state = "auth_error" if exc.error_class == "auth_error" else "degraded"
        results[key] = state
        async with pool.connection() as conn:
            await conn.execute(
                """update profiles set connectivity = %s,
                       capabilities = coalesce(%s, capabilities),
                       capabilities_checked_at = case when %s::jsonb is null then capabilities_checked_at else %s end
                   where integration_id = %s and profile_key = %s""",
                (state, json.dumps(caps["features"]) if caps else None, json.dumps(caps["features"]) if caps else None,
                 now, integration_id, key),
            )
    return {"integration_id": integration_id, "connectivity": connectivity, "contract_state": contract,
            "observed_version": observed, "profiles": results}


async def _probe_status_only(pool: AsyncConnectionPool, registry: Registry, hermes: HermesConnector,
                             integration_id: str, now: datetime) -> dict:
    """Unauthenticated liveness only. No token is held or sent for these environments."""
    i = registry.integration(integration_id)
    connectivity, error_class = "online", None
    if problem := await resolved_problem(i["base_url"]):
        connectivity, error_class = "offline", "unreachable" if problem == "does not resolve" else "base_url_refused"
    else:
        try:
            resp = await hermes._client.get(i["base_url"] + "/healthz")
            body = resp.json() if resp.status_code == 200 else {}
            if not (body.get("ok") is True and body.get("status") == "live"):
                connectivity, error_class = "degraded", f"HTTP {resp.status_code}"
        except (httpx.HTTPError, ValueError) as exc:  # transport errors and bad JSON both mean "not live"
            connectivity, error_class = "offline", type(exc).__name__
    async with pool.connection() as conn:
        await conn.execute(
            """update integrations set connectivity = %s, last_attempt_at = %s,
                   last_success_at = case when %s = 'online' then %s else last_success_at end, last_error_class = %s
               where id = %s""", (connectivity, now, connectivity, now, error_class, integration_id))
        await conn.execute("update profiles set connectivity = %s where integration_id = %s",
                           (connectivity, integration_id))
    return {"integration_id": integration_id, "connectivity": connectivity, "status_only": True}


async def _probe_webhook(pool: AsyncConnectionPool, registry: Registry, connector: WebhookConnector,
                         integration_id: str, now: datetime) -> dict:
    """A webhook agent has no version or capabilities. Connectivity: with a health_url, a signed GET (2xx = online);
    without one, online after a 2xx POST in the last 24 h (integrations.webhook_last_ok_at), else unknown. Contract: `ok` once Task 10's Test connection
    passed for this exact webhook block (integrations.webhook_contract_sha256), else unknown."""
    i = registry.integration(integration_id)
    target = registry.target(integration_id, i["main_profile"])
    error_class = None
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "select webhook_contract_sha256, webhook_last_ok_at from integrations where id = %s",
            (integration_id,))).fetchone()
    if target.health_url:
        out = await connector.health(target)
        connectivity = {"delivered": "online", "auth_error": "auth_error", "not_sent": "offline"}.get(
            out["outcome"], "degraded")
        if connectivity != "online":
            error_class = "base_url_refused" if out["error"] == "address_refused" \
                else "auth_error" if connectivity == "auth_error" \
                else "unreachable" if connectivity == "offline" else out["error"]
    else:
        last = row["webhook_last_ok_at"] if row else None
        connectivity = "online" if last and last > now - WEBHOOK_ONLINE_FOR else "unknown"
    contract = "ok" if row and row["webhook_contract_sha256"] == webhook_config_hash(i) else "unknown"
    async with pool.connection() as conn:
        await conn.execute(
            """update integrations set connectivity = %s, contract_state = %s, last_attempt_at = %s,
                   last_success_at = case when %s = 'online' then %s else last_success_at end,
                   last_error_class = %s where id = %s""",
            (connectivity, contract, now, connectivity, now, error_class, integration_id))
        await conn.execute("update profiles set connectivity = %s where integration_id = %s and profile_key = %s",
                           (connectivity, integration_id, i["main_profile"]))
    return {"integration_id": integration_id, "connectivity": connectivity, "contract_state": contract,
            "observed_version": None, "profiles": {i["main_profile"]: connectivity}}
