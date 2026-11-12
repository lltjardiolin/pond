"""Shared request dependencies."""
from fastapi import Depends, HTTPException, Request

from ..auth import Principal, principal_from_request


async def current_principal(request: Request) -> Principal:
    principal = await principal_from_request(request.app.state.pool, request)
    if principal is None:
        raise HTTPException(401, "sign in required")
    return principal


async def owner(principal: Principal = Depends(current_principal)) -> Principal:
    if principal.role != "owner":
        raise HTTPException(403, "owner role required")
    return principal
