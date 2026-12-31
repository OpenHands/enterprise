"""LLM gateway admin API: the org's gateway configuration and its members' keys.

Mounted with the relay when CUSTOMER_GATEWAY_ENABLED=true. Every route requires
``require_llm_gateway_admin``. Configurations and keys are checked against the gateway
before they are saved. No route returns a member's key.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, SecretStr

from openhands.app_server.user_auth import get_user_id
from server.llm_gateway import admin_service
from server.llm_gateway.admin_access import require_llm_gateway_admin
from server.llm_gateway.admin_service import (
    GatewayAdminError,
    GatewayKeysWouldBeRemoved,
)
from server.llm_gateway.contract import ProbeResult
from server.routes.org_secret_validation import OrgSecretValidationRoute
from server.services.audit_service import (
    CATEGORY_ORGANIZATION,
    ORG_LLM_GATEWAY_MEMBER_KEY_SET,
    ORG_LLM_GATEWAY_UPDATED,
    TARGET_LLM_GATEWAY,
    TARGET_LLM_GATEWAY_MEMBER_KEY,
    audit_snapshot,
    field_changes,
    record_audit_event,
)


class _Body(BaseModel):
    model_config = ConfigDict(extra='forbid')


class GatewayConfigUpdate(_Body):
    config: dict[str, Any]
    enabled: bool
    # Required to change the scheme, host or port: that removes every member's key.
    remove_member_keys: bool = False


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
    if isinstance(exc, GatewayKeysWouldBeRemoved):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
    )


def _gateway_fields(gateway: dict[str, Any] | None) -> dict[str, Any] | None:
    """What the audit event compares: the redacted config and the switch."""
    if gateway is None:
        return None
    return {**(gateway['config'] or {}), 'enabled': gateway['enabled']}


_KEY_FIELDS = (
    'credential_version',
    'allowed_models',
    'enabled',
    'fingerprint',
    'last_validated_at',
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
        request: Request,
        org_id: UUID,
        body: GatewayConfigUpdate,
        actor: str = Depends(require_llm_gateway_admin),
        admin_id: str = Depends(get_user_id),
    ) -> OrgGatewayResponse:
        """Probe the gateway, then save. Turning the gateway on sets ``enabled_since``.

        A save with ``enabled: false`` is not probed, so a gateway that is down can
        still be switched off. It is probed when it is turned back on.

        Changing the scheme, host or port answers 409 unless ``remove_member_keys``
        is true, because it removes every member's key: the relay would otherwise
        send them to the new host. ``PUT`` replaces the whole config."""
        before = await audit_snapshot(admin_service.org_gateway(org_id))
        try:
            saved = await admin_service.set_org_gateway(
                org_id,
                body.config,
                enabled=body.enabled,
                actor=actor,
                check_with_gateway=True,
                remove_member_keys=body.remove_member_keys,
            )
        except GatewayAdminError as exc:
            raise _refused(exc) from None
        after = await _gateway_or_404(org_id)
        await record_audit_event(
            request,
            user_id=admin_id,
            org_id=org_id,
            action=ORG_LLM_GATEWAY_UPDATED,
            category=CATEGORY_ORGANIZATION,
            target_type=TARGET_LLM_GATEWAY,
            target_id=saved.gateway_id,
            target_name=saved.gateway_id,
            changes=field_changes(
                TARGET_LLM_GATEWAY,
                _gateway_fields(before),
                _gateway_fields(after.model_dump(mode='json')),
            ),
            metadata={
                'remove_member_keys': body.remove_member_keys,
                'member_keys_removed': saved.member_keys_removed,
            },
        )
        return after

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
        request: Request,
        org_id: UUID,
        user_id: UUID,
        body: MemberKeyUpdate,
        actor: str = Depends(require_llm_gateway_admin),
        admin_id: str = Depends(get_user_id),
    ) -> MemberKeyStatus:
        """Set or rotate one member's key. Saved only if the gateway accepts it.

        ``last_validated_at`` stays empty when the gateway's ``/models`` needs no key,
        because then the check could not tell a good key from a bad one."""
        before = await audit_snapshot(admin_service.member_key_status(org_id, user_id))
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
        await record_audit_event(
            request,
            user_id=admin_id,
            org_id=org_id,
            action=ORG_LLM_GATEWAY_MEMBER_KEY_SET,
            category=CATEGORY_ORGANIZATION,
            target_type=TARGET_LLM_GATEWAY_MEMBER_KEY,
            target_id=str(user_id),
            target_name=row['email'],
            changes=field_changes(
                TARGET_LLM_GATEWAY_MEMBER_KEY,
                {f: before[f] for f in _KEY_FIELDS} if before else None,
                {f: row[f] for f in _KEY_FIELDS},
            ),
            metadata={'validated': row['last_validated_at'] is not None},
        )
        return MemberKeyStatus(**row)

    return router
