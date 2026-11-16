"""Shared request dependencies.

Release 3.4: every route carries a role tag. `allow(*roles)` builds the dependency that lets only those roles in
(401 unsigned, 403 otherwise); `owner` and `signed_in` are the two in use, and `public` marks a route anyone may call
(sign-in, /healthz, the agents' reply hooks, the SPA fallback). `route_roles` reads a route's tag back; the test
tests/test_route_roles.py fails on any API route without one."""
from collections.abc import Callable

from fastapi import Depends, HTTPException, Request

from ..auth import Principal, principal_from_request

ROLES = frozenset({"owner", "member"})
PUBLIC = "public"


async def current_principal(request: Request) -> Principal:
    """The signed-in person, any role. Only an inner helper: routes use an `allow(...)`-built dependency."""
    principal = await principal_from_request(request.app.state.pool, request)
    if principal is None:
        raise HTTPException(401, "sign in required")
    return principal


def allow(*roles: str) -> Callable:
    """A dependency that returns the Principal when the caller's role is one of `roles`."""
    allowed = frozenset(roles)
    if not allowed or not allowed <= ROLES:
        raise ValueError(f"unknown roles: {sorted(allowed - ROLES) or 'none given'}")

    async def dependency(principal: Principal = Depends(current_principal)) -> Principal:
        if principal.role not in allowed:
            raise HTTPException(403, "not allowed for your role")
        return principal

    dependency.__uacc_roles__ = allowed
    dependency.__name__ = "allow_" + "_".join(sorted(allowed))
    return dependency


owner = allow("owner")
signed_in = allow("owner", "member")


async def public() -> None:
    """Marks a route anyone may call; the route does its own checks, if any."""


public.__uacc_roles__ = frozenset({PUBLIC})


def route_roles(route) -> frozenset[str] | None:
    """The role tag of a route (an APIRoute, or a fastapi RouteContext for an included one): the roles of every tagged
    dependency found in its dependency tree. All tagged dependencies run, so several tags mean their intersection
    (`public` adds no restriction). None when the route carries no tag."""
    tags: list[frozenset[str]] = []

    def walk(dependant) -> None:
        roles = getattr(dependant.call, "__uacc_roles__", None)
        if roles is not None:
            tags.append(roles)
        for sub in dependant.dependencies:
            walk(sub)

    walk(route.dependant)
    if not tags:
        return None
    restricting = [t for t in tags if PUBLIC not in t]
    if not restricting:
        return frozenset({PUBLIC})
    out = restricting[0]
    for t in restricting[1:]:
        out &= t
    return out
