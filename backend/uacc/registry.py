"""Integration registry: config file -> database rows -> validated connector Targets.

Base URLs come only from the owner-controlled config file, never from requests (SSRF control, PRD 22.3).
"""
import hashlib
import json
from datetime import UTC, datetime

import httpx

from psycopg_pool import AsyncConnectionPool

from . import policy
from .connectors.base import ConnectorError, ContractMismatch, NotFound, Target, UnsupportedCapability
from .connectors.hermes import CONNECTOR_VERSION, HermesConnector


def load_config(path) -> list[dict]:
    return json.loads(path.read_text())["integrations"]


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
                {**i, "cv": CONNECTOR_VERSION, "status_only": i.get("status_only", False),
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


class Registry:
    def __init__(self, integrations: list[dict]):
        self._by_id = {i["id"]: i for i in integrations}

    def integration_ids(self) -> list[str]:
        return list(self._by_id)

    def target(self, integration_id: str, profile_key: str) -> Target:
        i = self._by_id.get(integration_id)
        if not i:
            raise NotFound("unknown integration")
        if i.get("status_only") or i["runtime_kind"] != "hermes":
            raise UnsupportedCapability("status-only environment")
        p = next((p for p in i["profiles"] if p["key"] == profile_key), None)
        if not p:
            raise NotFound("unknown profile")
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
            names.add(i["display_name"])
            names.update(p["display_name"] for p in i["profiles"])
        return names

    def main_agents(self) -> dict[str, tuple[str, str]]:
        """Lower-case main-agent display name -> (integration_id, profile_key), e.g. "atlas" -> ORBIT's default."""
        out = {}
        for i in self._by_id.values():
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


async def probe(pool: AsyncConnectionPool, registry: Registry, hermes: HermesConnector, integration_id: str) -> dict:
    """Health + version pin + per-profile capability check. Connectivity is stored, never inferred."""
    now = datetime.now(UTC)
    if registry.integration(integration_id).get("status_only"):
        return await _probe_status_only(pool, registry, hermes, integration_id, now)
    main = registry.integration(integration_id).get("main_profile") or "default"
    default = registry.target(integration_id, main)
    connectivity, contract, observed, error_class = "online", "ok", None, None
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
        # Only the main agent is managed; other profiles are left untouched (owner decision 2026-10-14).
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
