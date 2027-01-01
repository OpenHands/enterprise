"""LLM gateway admin API: the org's gateway configuration and its members' keys.

Mounted with the relay when CUSTOMER_GATEWAY_ENABLED=true. Every route requires
``require_llm_gateway_admin`` and every write is in the org's audit log.
Configurations and keys are checked against the gateway before they are saved. No
route returns a member's key. The guide is
https://docs.openhands.dev/enterprise/integrations/customer-llm-gateway.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from openhands.app_server.user_auth import get_user_id
from server.llm_gateway import admin_service
from server.llm_gateway.admin_access import require_llm_gateway_admin
from server.llm_gateway.admin_service import (
    MAX_IMPORT_ROWS,
    GatewayAdminError,
    GatewayKeysWouldBeRemoved,
    GatewayMemberKeyNotFound,
    ImportRow,
)
from server.llm_gateway.contract import ProbeResult
from server.routes.org_secret_validation import OrgSecretValidationRoute
from server.services.audit_service import (
    CATEGORY_ORGANIZATION,
    ORG_LLM_GATEWAY_MEMBER_KEY_REMOVED,
    ORG_LLM_GATEWAY_MEMBER_KEY_SET,
    ORG_LLM_GATEWAY_MEMBER_KEY_UPDATED,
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


class MemberKeyEnabledUpdate(_Body):
    enabled: bool


class MemberKeyImportRow(_Body):
    # Exactly one of the two; a row with neither or both is reported, not refused.
    user_id: UUID | None = None
    email: str | None = None
    key: SecretStr
    models: list[str]


class MemberKeyImport(_Body):
    rows: list[MemberKeyImportRow] = Field(min_length=1, max_length=MAX_IMPORT_ROWS)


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
    # None when moving the gateway to another host cleared the key: the member
    # needs a new one, and keeps their enabled state.
    fingerprint: str | None
    credential_version: int
    enabled: bool
    allowed_models: list[str]
    last_validated_at: datetime | None


class MemberKeyImportResult(BaseModel):
    row: int
    user_id: UUID | None
    email: str | None
    saved: bool
    # Why the row was not saved; None when it was.
    detail: str | None
    status: MemberKeyStatus | None


class MemberKeyImportResponse(BaseModel):
    saved: int
    failed: int
    results: list[MemberKeyImportResult]


def _refused(exc: GatewayAdminError) -> HTTPException:
    if isinstance(exc, GatewayKeysWouldBeRemoved):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, GatewayMemberKeyNotFound):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
    )


def _key_fields(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """What a member-key audit event compares. Never the key."""
    return None if row is None else {f: row[f] for f in _KEY_FIELDS}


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
                TARGET_LLM_GATEWAY_MEMBER_KEY, _key_fields(before), _key_fields(row)
            ),
            metadata={'validated': row['last_validated_at'] is not None},
        )
        return MemberKeyStatus(**row)

    @router.patch('/credentials/{user_id}')
    async def patch_member_key(
        request: Request,
        org_id: UUID,
        user_id: UUID,
        body: MemberKeyEnabledUpdate,
        actor: str = Depends(require_llm_gateway_admin),
        admin_id: str = Depends(get_user_id),
    ) -> MemberKeyStatus:
        """Turn one member's key off or on. The gateway is not called.

        Turning it off revokes the member's outstanding inference tokens: running
        sandboxes are refused on their next request. Turning it back on lets new
        conversations through; sandboxes started before the disable stay refused
        until they get a new token."""
        before = await audit_snapshot(admin_service.member_key_status(org_id, user_id))
        try:
            await admin_service.set_member_enabled(
                org_id, user_id, body.enabled, actor=actor
            )
        except GatewayAdminError as exc:
            raise _refused(exc) from None
        row = await admin_service.member_key_status(org_id, user_id)
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f'user {user_id} holds no key in this organization',
            )
        await record_audit_event(
            request,
            user_id=admin_id,
            org_id=org_id,
            action=ORG_LLM_GATEWAY_MEMBER_KEY_UPDATED,
            category=CATEGORY_ORGANIZATION,
            target_type=TARGET_LLM_GATEWAY_MEMBER_KEY,
            target_id=str(user_id),
            target_name=row['email'],
            changes=field_changes(
                TARGET_LLM_GATEWAY_MEMBER_KEY, _key_fields(before), _key_fields(row)
            ),
        )
        return MemberKeyStatus(**row)

    @router.delete('/credentials/{user_id}', status_code=status.HTTP_204_NO_CONTENT)
    async def delete_member_key(
        request: Request,
        org_id: UUID,
        user_id: UUID,
        actor: str = Depends(require_llm_gateway_admin),
        admin_id: str = Depends(get_user_id),
    ) -> Response:
        """Remove one member's key. Running sandboxes lose access on their next
        request. The member needs a new key, set with ``PUT``, to use the gateway again."""
        before = await audit_snapshot(admin_service.member_key_status(org_id, user_id))
        try:
            await admin_service.remove_member_key(org_id, user_id, actor=actor)
        except GatewayAdminError as exc:
            raise _refused(exc) from None
        await record_audit_event(
            request,
            user_id=admin_id,
            org_id=org_id,
            action=ORG_LLM_GATEWAY_MEMBER_KEY_REMOVED,
            category=CATEGORY_ORGANIZATION,
            target_type=TARGET_LLM_GATEWAY_MEMBER_KEY,
            target_id=str(user_id),
            target_name=before['email'] if before else None,
            changes=field_changes(
                TARGET_LLM_GATEWAY_MEMBER_KEY, _key_fields(before), None
            ),
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post('/credentials/import')
    async def import_member_keys(
        request: Request,
        org_id: UUID,
        body: MemberKeyImport,
        actor: str = Depends(require_llm_gateway_admin),
        admin_id: str = Depends(get_user_id),
    ) -> MemberKeyImportResponse:
        """Set or rotate many members' keys, each checked against the gateway first.

        Rows name a member by ``user_id`` or ``email``. Each row is saved or refused
        on its own, so the answer is 200 with one result per row, in order, even
        when some rows fail. A member named by more than one row is refused in all
        of them. Send a failed row again on its own, or in a new import, once it is
        fixed."""
        before = await audit_snapshot(admin_service.member_status(org_id))
        before_by_user = {r['user_id']: r for r in before or []}
        try:
            outcomes = await admin_service.import_member_keys(
                org_id,
                [
                    ImportRow(
                        key=r.key.get_secret_value(),
                        models=r.models,
                        user_id=r.user_id,
                        email=r.email,
                    )
                    for r in body.rows
                ],
                actor=actor,
            )
        except GatewayAdminError as exc:
            raise _refused(exc) from None
        after = {r['user_id']: r for r in await admin_service.member_status(org_id)}
        results = []
        for out in outcomes:
            row = after.get(out.user_id) if out.error is None else None
            results.append(
                MemberKeyImportResult(
                    row=out.row,
                    user_id=out.user_id,
                    email=row['email'] if row else out.email,
                    saved=out.error is None,
                    detail=out.error,
                    status=MemberKeyStatus(**row) if row else None,
                )
            )
            if out.error is not None or row is None:
                continue
            await record_audit_event(
                request,
                user_id=admin_id,
                org_id=org_id,
                action=ORG_LLM_GATEWAY_MEMBER_KEY_SET,
                category=CATEGORY_ORGANIZATION,
                target_type=TARGET_LLM_GATEWAY_MEMBER_KEY,
                target_id=str(out.user_id),
                target_name=row['email'],
                changes=field_changes(
                    TARGET_LLM_GATEWAY_MEMBER_KEY,
                    _key_fields(before_by_user.get(out.user_id)),
                    _key_fields(row),
                ),
                metadata={
                    'validated': row['last_validated_at'] is not None,
                    'import': True,
                },
            )
        saved = sum(r.saved for r in results)
        return MemberKeyImportResponse(
            saved=saved, failed=len(results) - saved, results=results
        )

    return router
