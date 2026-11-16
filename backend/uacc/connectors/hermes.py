"""Hermes Agent connector (api_server). Every call goes through an explicit endpoint allowlist.

The allowlist, the send route and the contract tests follow the Hermes api_server capabilities this was tested with.
"""
import re
from typing import Any

import httpx

from .. import secrets
from .base import (AuthFailed, Busy, ConnectorError, ContractMismatch, NotFound, Target, Unreachable,
                   UnsupportedCapability)

CONNECTOR_VERSION = "hermes-connector/1"

# (method, path template) -> enabled. Anything absent is refused before any network I/O.
# Disabled entries are known routes that stay off until contract-tested (FR-006, FR-027).
ALLOWLIST: dict[tuple[str, str], bool] = {
    ("GET", "/health"): True,
    ("GET", "/v1/capabilities"): True,
    ("GET", "/api/sessions"): True,
    ("GET", "/api/sessions/{session_id}"): True,
    ("GET", "/api/sessions/{session_id}/messages"): True,
    ("POST", "/v1/runs"): True,
    ("GET", "/v1/runs/{run_id}"): True,
    ("GET", "/v1/runs/{run_id}/events"): True,
    ("POST", "/v1/runs/{run_id}/stop"): False,
    ("POST", "/v1/runs/{run_id}/steer"): False,
    ("POST", "/v1/runs/{run_id}/approval"): False,
}

_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")


def _render(template: str, params: dict[str, str]) -> str:
    """Fill a template; IDs are validated so a native ID can never inject path segments or queries."""
    for name, value in params.items():
        if not _SAFE_SEGMENT.match(value) or value.startswith("."):
            raise NotFound(f"invalid {name}")
        template = template.replace("{" + name + "}", value)
    return template


class HermesConnector:
    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    async def _call(self, target: Target, method: str, template: str, *, params: dict[str, str] | None = None,
                    query: dict[str, Any] | None = None, json: Any = None, headers: dict[str, str] | None = None,
                    auth: bool = True) -> httpx.Response:
        if not isinstance(target, Target):  # a webhook agent (connectors.webhook) has no Hermes API at all
            raise UnsupportedCapability("not a Hermes agent")
        enabled = ALLOWLIST.get((method, template))
        if not enabled:
            raise UnsupportedCapability(f"{method} {template} is not enabled")
        path = _render(template, params or {})
        if target.use_profile_prefix and target.profile_key != "default":
            path = f"/p/{target.profile_key}{path}"
        req_headers = dict(headers or {})
        if auth:
            try:
                req_headers["Authorization"] = f"Bearer {secrets.resolve(target.secret_ref)}"
            except secrets.SecretUnavailable as exc:
                raise AuthFailed(f"no usable key for {target.integration_id}/{target.profile_key}: {exc}") from None
        try:
            resp = await self._client.request(method, target.base_url + path, params=query, json=json,
                                              headers=req_headers)
        except httpx.TimeoutException:
            raise Unreachable("timeout") from None
        except httpx.TransportError as exc:
            raise Unreachable(type(exc).__name__) from None
        if resp.status_code == 401 or resp.status_code == 403:
            raise AuthFailed(f"HTTP {resp.status_code}")
        if resp.status_code == 404:
            raise NotFound("not found")
        if resp.status_code == 429:
            raise Busy(resp.headers.get("Retry-After", "1"))
        if resp.status_code >= 500:
            raise Unreachable(f"HTTP {resp.status_code}")
        if resp.status_code >= 400 and resp.status_code != 409:
            raise ConnectorError(f"HTTP {resp.status_code}")
        return resp

    @staticmethod
    def _json(resp: httpx.Response) -> Any:
        try:
            return resp.json()
        except ValueError:
            raise ContractMismatch("non-JSON response") from None

    async def health(self, target: Target) -> dict:
        body = self._json(await self._call(target, "GET", "/health", auth=False))
        if body.get("platform") != "hermes-agent" or "version" not in body:
            raise ContractMismatch("unexpected health shape")
        return body

    async def capabilities(self, target: Target) -> dict:
        body = self._json(await self._call(target, "GET", "/v1/capabilities"))
        if "features" not in body or "endpoints" not in body:
            raise ContractMismatch("unexpected capabilities shape")
        return body

    async def list_sessions(self, target: Target, *, limit: int = 50, offset: int = 0) -> dict:
        body = self._json(await self._call(target, "GET", "/api/sessions",
                                           query={"limit": min(limit, 200), "offset": max(offset, 0)}))
        if not isinstance(body.get("data"), list):
            raise ContractMismatch("unexpected sessions shape")
        return body

    async def get_session(self, target: Target, native_session_id: str) -> dict:
        return self._json(await self._call(target, "GET", "/api/sessions/{session_id}",
                                           params={"session_id": native_session_id}))

    async def get_messages(self, target: Target, native_session_id: str) -> dict:
        body = self._json(await self._call(target, "GET", "/api/sessions/{session_id}/messages",
                                           params={"session_id": native_session_id}))
        if not isinstance(body.get("data"), list) or "session_id" not in body:
            raise ContractMismatch("unexpected messages shape")
        return body

    async def create_run(self, target: Target, *, session_id: str | None, text: str, idempotency_key: str) -> dict:
        """Admit a run; with session_id it continues that session, without it Hermes opens a new one (H7-F F1).
        Replays with the same key return the same run."""
        body = {"input": text, **({"session_id": session_id} if session_id else {})}
        resp = await self._call(target, "POST", "/v1/runs", json=body, headers={"Idempotency-Key": idempotency_key})
        body = self._json(resp)
        if resp.status_code == 409:
            raise ContractMismatch("idempotency key reused with a different payload")
        if "run_id" not in body:
            raise ContractMismatch("unexpected run admission shape")
        body["replayed"] = resp.headers.get("Idempotency-Replayed") == "true" or bool(body.get("replayed"))
        return body

    async def get_run(self, target: Target, native_run_id: str) -> dict:
        return self._json(await self._call(target, "GET", "/v1/runs/{run_id}", params={"run_id": native_run_id}))
