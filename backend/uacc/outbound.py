"""The one outbound HTTP transport for agents and webhooks (Release 3.3 Task 9).

Every connection is made to an address that was checked: the host is resolved once, every address it resolves to
must pass the host's rule, and the TCP connection goes to that checked address (the URL's name is kept for the Host
header and for TLS: SNI and certificate checks still use the name, so a ts.net certificate keeps working). httpx
never resolves the name again, so a name that changes between the check and the connect (DNS rebinding) cannot
reach another address. The rules:

- an agent host (`localhost`, a loopback or tailnet IP literal, or `<label>.<tailnet suffix>`): loopback or
  tailnet addresses only (registry.base_url_problem, Task 1);
- a webhook host listed exactly in UACC_WEBHOOK_HOSTS: public addresses only (never private, loopback, link-local,
  CGNAT or the tailnet, multicast, reserved, IPv4-mapped or NAT64);
- any other host: refused before any lookup.

Release 3.4 Task 7: the catalog client (`client(settings, public_hosts=...)`, for outside connectors such as Apollo)
has one rule only: the host is exactly one of `public_hosts` (a DNS name, never an IP literal), the port is 443, and
every resolved address is public. Agent hosts and webhook hosts are refused on that client.

A name that does not resolve fails closed (no connection). Redirects are never followed and no proxy from the
environment is used. Push and the LLM providers keep their own client; only agents and webhooks use this one.
"""
import asyncio
import re
import socket
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network

import httpcore
import httpx

LOOPBACK_V4 = ip_network("127.0.0.0/8")
LOOPBACK_V6 = IPv6Address("::1")
TAILNET_V4 = ip_network("100.64.0.0/10")
TAILNET_V6 = ip_network("fd7a:115c:a1e0::/48")
NAT64 = (ip_network("64:ff9b::/96"), ip_network("64:ff9b:1::/48"))
_LABEL = re.compile(r"[a-z0-9-]{1,63}")
_HOSTNAME = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}")
RESOLVE_TIMEOUT_S = 10.0


def address_allowed(addr) -> bool:
    """Loopback (127.0.0.0/8, ::1) or the tailnet's own ranges. An IPv4-mapped IPv6 address is not let through."""
    return addr in LOOPBACK_V4 or addr == LOOPBACK_V6 or addr in TAILNET_V4 or addr in TAILNET_V6


def public_address(addr) -> bool:
    """A globally routable unicast address: not private, loopback, link-local, CGNAT (so not the tailnet either),
    multicast, reserved or unspecified, not deprecated IPv6 site-local (fec0::/10), and not an IPv6 form that carries an IPv4 address (mapped, NAT64, 6to4,
    Teredo), whose IPv4 part could be any of those."""
    if not addr.is_global or addr.is_multicast or addr.is_reserved:
        return False
    if isinstance(addr, IPv6Address):
        if addr.ipv4_mapped or addr.sixtofour or addr.teredo or addr.is_site_local or any(addr in n for n in NAT64):
            return False
        if addr in TAILNET_V6:
            return False
    return not (isinstance(addr, IPv4Address) and addr in TAILNET_V4)


def ip_literal(host: str):
    """The host as an IP address (dotted or colon form only), or None."""
    try:
        return ip_address(host)
    except ValueError:
        return None


def agent_host(host: str, tailnet_suffix: str) -> bool:
    """Whether `host` is one the agent rule allows by name: localhost, a loopback or tailnet IP literal, or exactly one
    label under this tailnet's suffix (never any `.ts.net`)."""
    host = (host or "").lower()
    if host == "localhost":
        return True
    if (addr := ip_literal(host)) is not None:
        return address_allowed(addr)
    suffix = (tailnet_suffix or "").lower().strip(".")
    return bool(suffix and host.endswith("." + suffix) and _LABEL.fullmatch(host[:-len(suffix) - 1]))


def listed_host(host: str, webhook_hosts, port: int = 443) -> bool:
    """A DNS name (never an IP literal) that UACC_WEBHOOK_HOSTS lists exactly (case-insensitive, no wildcards), on
    port 443, or on the port the entry names ("host:port")."""
    host = (host or "").lower()
    if ip_literal(host) is not None or not _HOSTNAME.fullmatch(host):
        return False
    entries = {str(h).strip().lower() for h in webhook_hosts or ()}
    return (port == 443 and host in entries) or f"{host}:{port}" in entries


def catalog_host(host: str, public_hosts, port: int) -> bool:
    """A DNS name (never an IP literal) listed exactly in `public_hosts` (lower-case, no wildcards), on port 443."""
    host = (host or "").lower()
    if port != 443 or ip_literal(host) is not None or not _HOSTNAME.fullmatch(host):
        return False
    return host in {str(h).strip().lower() for h in public_hosts}


def address_rule(host: str, *, tailnet_suffix: str, webhook_hosts=(), port: int = 443, public_hosts=None):
    """The check every resolved address of `host` must pass, or None when the host (or, for a listed host, the
    port) is refused. With `public_hosts` (the catalog client) only those hosts, on 443, at public addresses."""
    if public_hosts is not None:
        return public_address if catalog_host(host, public_hosts, port) else None
    if agent_host(host, tailnet_suffix):
        return address_allowed
    if listed_host(host, webhook_hosts, port):
        return public_address
    return None


async def resolve(host: str, port: int) -> list[str]:
    """Every address `host` resolves to (TCP). Tests replace this; OSError when the name does not resolve."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


class AddressRefused(httpcore.ConnectError):
    """The host, or an address it resolved to, breaks the rule: no connection was made."""


def refused(exc: BaseException) -> bool:
    """Whether an httpx error came from this transport's address rule (no connection was made)."""
    while exc is not None:
        if isinstance(exc, AddressRefused):
            return True
        exc = exc.__cause__
    return False


async def checked_addresses(host: str, port: int, rule) -> list[str]:
    """Resolve once and check every address; refuses the whole name if any address breaks the rule (a name with one
    good and one bad address could be steered to the bad one)."""
    literal = ip_literal(host)
    if literal is not None:
        addrs = [host]
    else:
        try:
            addrs = await asyncio.wait_for(resolve(host, port), RESOLVE_TIMEOUT_S)
        except (OSError, UnicodeError, asyncio.TimeoutError):
            raise httpcore.ConnectError(f"{host} does not resolve") from None
        if not addrs:
            raise httpcore.ConnectError(f"{host} does not resolve")
    out = []
    for raw in addrs:
        addr = ip_literal(str(raw).split("%")[0])
        if addr is None or not rule(addr):
            raise AddressRefused(f"{host} resolves to an address the rule does not allow")
        out.append(str(addr))
    return out


class GuardedBackend(httpcore.AsyncNetworkBackend):
    """httpcore network backend: resolves and checks the host, then connects to the checked address."""

    def __init__(self, *, tailnet_suffix: str, webhook_hosts=(), inner: httpcore.AsyncNetworkBackend | None = None,
                 public_hosts: tuple[str, ...] | None = None):
        self._suffix = tailnet_suffix
        self._hosts = tuple(webhook_hosts or ())
        self._public = None if public_hosts is None else tuple(public_hosts)
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        rule = address_rule(host, tailnet_suffix=self._suffix, webhook_hosts=self._hosts, port=port,
                            public_hosts=self._public)
        if rule is None:
            raise AddressRefused(f"{host}:{port} is not a host this client may reach")
        last: Exception | None = None
        for addr in await checked_addresses(host, port, rule):
            try:
                return await self._inner.connect_tcp(addr, port, timeout=timeout, local_address=local_address,
                                                     socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        raise last  # every checked address failed to connect

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AddressRefused("unix sockets are not used")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class GuardedTransport(httpx.AsyncHTTPTransport):
    """httpx's transport with the connection pool built on GuardedBackend (no proxy, no environment settings)."""

    def __init__(self, *, tailnet_suffix: str, webhook_hosts=(), inner: httpcore.AsyncNetworkBackend | None = None,
                 public_hosts: tuple[str, ...] | None = None):
        super().__init__(trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False), max_connections=100,
            max_keepalive_connections=20, keepalive_expiry=5.0,
            network_backend=GuardedBackend(tailnet_suffix=tailnet_suffix, webhook_hosts=webhook_hosts, inner=inner,
                                           public_hosts=public_hosts))


def client(settings, *, public_hosts: tuple[str, ...] | None = None,
           inner: httpcore.AsyncNetworkBackend | None = None) -> httpx.AsyncClient:
    """The guarded HTTP client, no redirects, no environment proxies. Without `public_hosts`: the agents' and
    webhooks' client. With it: the catalog client, which reaches only those hosts (443, public addresses); agent and
    webhook hosts are refused on it. An empty tuple reaches nothing."""
    if public_hosts is not None:
        if isinstance(public_hosts, str) or not all(isinstance(h, str) for h in public_hosts):
            raise TypeError("public_hosts must be a tuple of host names")
        public_hosts = tuple(public_hosts)
        return httpx.AsyncClient(
            timeout=settings.connector_timeout_seconds, follow_redirects=False, trust_env=False,
            transport=GuardedTransport(tailnet_suffix="", webhook_hosts=(), inner=inner, public_hosts=public_hosts))
    return httpx.AsyncClient(
        timeout=settings.connector_timeout_seconds, follow_redirects=False, trust_env=False,
        transport=GuardedTransport(tailnet_suffix=settings.tailnet_suffix, webhook_hosts=settings.webhook_hosts,
                                   inner=inner))
