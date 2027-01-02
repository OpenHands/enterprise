"""``GET /api/v1/flavors``: the flavors the signed-in caller may open.

Agent Canvas asks this when it is opened at a flavor's path, and shows the
flavor only when it is listed here. The answer depends on the caller and the
organization they are working in, so it is not part of the anonymous
web-client config.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from openhands.app_server.user_auth import get_user_auth, get_user_id
from server.auth.org_context import EFFECTIVE_ORG_ID
from server.flavors.service import enabled_flavors

flavors_router = APIRouter(prefix='/api/v1/flavors', tags=['Flavors'])


class FlavorInfo(BaseModel):
    id: str


class FlavorList(BaseModel):
    items: list[FlavorInfo]


@flavors_router.get('')
async def list_flavors(
    request: Request,
    user_id: str | None = Depends(get_user_id),
    org_id: UUID = EFFECTIVE_ORG_ID,
) -> FlavorList:
    email = await (await get_user_auth(request)).get_user_email()
    flavors = await enabled_flavors(user_id=user_id, org_id=str(org_id), email=email)
    return FlavorList(items=[FlavorInfo(id=flavor.id) for flavor in flavors])
