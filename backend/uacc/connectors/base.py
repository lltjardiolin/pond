"""Connector-neutral identity and error contract (PRD sections 12 and 12.1)."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Target:
    """A native addressable scope. Always built from the registry, never from a display name."""

    integration_id: str
    profile_key: str
    base_url: str
    use_profile_prefix: bool
    secret_ref: str | None


class ConnectorError(Exception):
    """Base for connector failures. `error_class` is safe to store and show; messages never hold secrets."""

    error_class = "connector_error"


class Unreachable(ConnectorError):
    error_class = "unreachable"


class AuthFailed(ConnectorError):
    error_class = "auth_error"


class NotFound(ConnectorError):
    error_class = "not_found"


class Busy(ConnectorError):
    """Native concurrency cap reached (Hermes 429)."""

    error_class = "busy"


class UnsupportedCapability(ConnectorError):
    """Operation is not on the allowlist or not supported by this runtime version."""

    error_class = "unsupported_capability"


class ContractMismatch(ConnectorError):
    error_class = "contract_mismatch"
