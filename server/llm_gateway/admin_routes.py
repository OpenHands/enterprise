"""LLM gateway admin API: the org's gateway configuration and its members' keys.

Mounted with the relay when CUSTOMER_GATEWAY_ENABLED=true. Every route requires
``require_llm_gateway_admin``. Configurations and keys are checked against the gateway
before they are saved. No route returns a member's key.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, SecretStr

from server.llm_gateway import admin_service
from server.llm_gateway.admin_access import require_llm_gateway_admin
from server.llm_gateway.admin_service import GatewayAdminError
from server.llm_gateway.contract import ProbeResult
from server.routes.org_secret_validation import OrgSecretValidationRoute


class _Body(BaseModel):
    model_config = ConfigDict(extra='forbid')


class GatewayConfigUpdate(_Body):
    config: dict[str, Any]
    enabled: bool


class GatewayConfigProbe(_Body):
    config: dict[str, Any]


class MemberKeyUpdate(_Body):
    key: SecretStr
    models: list[str]


class OrgGatewayResponse(BaseModel):
    gateway_id: str
    kind: str
    # Secret fields redacted; None when the stored config no longer validates.
    config: dict[str, Any] | None
    config_error: str | None
    enabled: bool
    enabled_since: datetime | None
    updated_by: str
    updated_at: datetime


class MemberKeyStatus(BaseModel):
    user_id: UUID
    email: str | None
    fingerprint: str
    credential_version: int
    enabled: bool
    allowed_models: list[str]
    last_validated_at: datetime | None


def _refused(exc: GatewayAdminError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
    )


async def _gateway_or_404(org_id: UUID) -> OrgGatewayResponse:
    gateway = await admin_service.org_gateway(org_id)
    if gateway is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='this organization has no LLM gateway',
        )
    return OrgGatewayResponse(**gateway)


def build_router() -> APIRouter:
    # The route class keeps 422s from echoing a submitted key or configuration.
    router = APIRouter(
        prefix='/api/organizations/{org_id}/llm-gateway',
        tags=['LLM gateway'],
        route_class=OrgSecretValidationRoute,
    )

    @router.get('')
    async def get_org_gateway(
        org_id: UUID, actor: str = Depends(require_llm_gateway_admin)
    ) -> OrgGatewayResponse:
        return await _gateway_or_404(org_id)

    @router.put('')
    async def put_org_gateway(
        org_id: UUID,
        body: GatewayConfigUpdate,
        actor: str = Depends(require_llm_gateway_admin),
    ) -> OrgGatewayResponse:
        """Probe the gateway, then save. Turning the gateway on sets ``enabled_since``.

        A save with ``enabled: false`` is not probed, so a gateway that is down can
        still be switched off. It is probed when it is turned back on."""
        try:
            await admin_service.set_org_gateway(
                org_id,
                body.config,
                enabled=body.enabled,
                actor=actor,
                check_with_gateway=True,
            )
        except GatewayAdminError as exc:
            raise _refused(exc) from None
        return await _gateway_or_404(org_id)

    @router.post('/probe')
    async def probe_org_gateway(
        org_id: UUID,
        body: GatewayConfigProbe,
        actor: str = Depends(require_llm_gateway_admin),
    ) -> ProbeResult:
        """Check a configuration against the gateway without saving it."""
        try:
            return await admin_service.probe_config(org_id, body.config)
        except GatewayAdminError as exc:
            raise _refused(exc) from None

    @router.get('/credentials')
    async def list_member_keys(
        org_id: UUID, actor: str = Depends(require_llm_gateway_admin)
    ) -> list[MemberKeyStatus]:
        return [
            MemberKeyStatus(**row) for row in await admin_service.member_status(org_id)
        ]

    @router.put('/credentials/{user_id}')
    async def put_member_key(
        org_id: UUID,
        user_id: UUID,
        body: MemberKeyUpdate,
        actor: str = Depends(require_llm_gateway_admin),
    ) -> MemberKeyStatus:
        """Set or rotate one member's key. Saved only if the gateway accepts it."""
        try:
            await admin_service.set_member_key(
                org_id,
                user_id,
                body.key.get_secret_value(),
                body.models,
                actor=actor,
                check_with_gateway=True,
            )
        except GatewayAdminError as exc:
            raise _refused(exc) from None
        row = await admin_service.member_key_status(org_id, user_id)
        if row is None:
            # Removed by a concurrent request between the save and this read.
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f'user {user_id} holds no key in this organization',
            )
        return MemberKeyStatus(**row)

    return router
