"""/api/v2/version (Release 3.6.2 Task 2): the build this server serves, for the "A new version of Pond is ready." bar.
Any signed-in person; the tailnet app only (not in connector.PUBLIC_PATHS, so the public host answers 404)."""
from fastapi import APIRouter, Depends, Request

from .deps import signed_in

router = APIRouter(prefix="/api/v2")


@router.get("/version", dependencies=[Depends(signed_in)])
async def version(request: Request):
    reader = getattr(request.app.state, "build_reader", None)
    return {"build": reader.build() if reader is not None else None}
