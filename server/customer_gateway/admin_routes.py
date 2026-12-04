"""Admin API for an org's gateway configuration and its members' gateway keys.

Mounted only when CUSTOMER_GATEWAY_ENABLED=true (see saas_server.py). The gateway
configuration holds a URL the server calls, so changing or probing it needs the
instance-level ``MANAGE_LLM_GATEWAY``. Members' keys need the org-level
``MANAGE_ORG_LLM_GATEWAY_CREDENTIALS``. Every route refuses the credentials a sandbox
holds, so agent code cannot reach it. No route returns a member's key.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, SecretStr

from openhands.app_server.user_auth import get_user_auth
from openhands.app_server.user_auth.user_auth import AuthType
from server.auth.authorization import Permission, require_permission
from server.customer_gateway import admin
from server.llm_gateway.contract import GatewayConfigError, ProbeResult
from storage.api_key_store import ApiKeyStore
from storage.customer_gateway_store import CustomerGatewayDenied

SANDBOX_REFUSED = 'Credentials held by a sandbox cannot manage the LLM gateway'


async def refuse_sandbox_credentials(request: Request) -> None:
    """Allows a browser session or an API key a person created. Refuses the sandbox
    session key and the keys created for a run (``OPENHANDS_API_KEY``, ``MCP_API_KEY``).
    Any other bearer has no key name and is refused too."""
    if 'X-Session-API-Key' in request.headers:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=SANDBOX_REFUSED)
    user_auth = await get_user_auth(request)
    auth_type = user_auth.get_auth_type()
    if auth_type == AuthType.COOKIE:
        return
    key_name = getattr(user_auth, 'api_key_name', None)
    if (
        auth_type == AuthType.BEARER
        and key_name is not None
        and not ApiKeyStore.is_sandbox_held_key_name(key_name)
    ):
        return
    raise HTTPException(status.HTTP_403_FORBIDDEN, detail=SANDBOX_REFUSED)


def gateway_transport() -> httpx.AsyncBaseTransport | None:
    """Overridden in tests to stand in for the customer's gateway."""
    return None


manage_gateway = require_permission(Permission.MANAGE_LLM_GATEWAY)
manage_credentials = require_permission(Permission.MANAGE_ORG_LLM_GATEWAY_CREDENTIALS)


def _actor(caller_id: str) -> str:
    return f'admin-api:{caller_id}'


@contextmanager
def _as_http_errors() -> Iterator[None]:
    try:
        yield
    except admin.GatewayCheckFailed as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={'error': 'gateway_check_failed', **exc.result.model_dump()},
        ) from exc
    except GatewayConfigError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={'error': 'invalid_request', 'detail': str(exc)},
        ) from exc
    except admin.GatewayNotConfigured as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={'error': 'gateway_not_configured', 'detail': str(exc)},
        ) from exc
    except CustomerGatewayDenied as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if exc.reason in ('no_credential', 'not_a_member')
            else status.HTTP_409_CONFLICT
        )
        raise HTTPException(code, detail={'error': exc.reason}) from exc


class GatewayConfigurationRequest(BaseModel):
    kind: Literal['openai_compatible'] = 'openai_compatible'
    gateway_id: str = Field(min_length=1, max_length=128)
    enabled: bool
    config: dict[str, Any]


class GatewayProbeRequest(BaseModel):
    kind: Literal['openai_compatible'] = 'openai_compatible'
    config: dict[str, Any]


class GatewayConfigurationResponse(BaseModel):
    org_id: UUID
    kind: str
    gateway_id: str
    enabled: bool
    enabled_since: datetime | None
    config: dict[str, Any]
    capabilities: list[str]
    config_error: str | None

    @classmethod
    def of(cls, c: admin.GatewayConfiguration) -> 'GatewayConfigurationResponse':
        return cls(
            org_id=c.org_id,
            kind=c.kind,
            gateway_id=c.gateway_id,
            enabled=c.enabled,
            enabled_since=c.enabled_since,
            config=c.config,
            capabilities=sorted(c.capabilities),
            config_error=c.config_error,
        )


class MemberCredentialStatus(BaseModel):
    user_id: UUID
    fingerprint: str
    credential_version: int
    policy_version: int
    allowed_models: list[str]
    enabled: bool


class SetCredentialRequest(BaseModel):
    key: SecretStr = Field(min_length=1)
    models: list[str] | None = Field(
        default=None,
        description='Catalog aliases the member may use. Omit when rotating a key '
        'to keep the current grants.',
    )


class SetCredentialResponse(BaseModel):
    user_id: UUID
    credential_version: int


class CredentialEnabledRequest(BaseModel):
    enabled: bool


class CredentialEnabledResponse(BaseModel):
    user_id: UUID
    enabled: bool
    policy_version: int


class MemberCredentialCheck(BaseModel):
    user_id: UUID
    fingerprint: str
    enabled: bool
    ok: bool
    detail: str | None
    unavailable_models: list[str]


def build_admin_router() -> APIRouter:
    router = APIRouter(
        prefix='/api/organizations/{org_id}/llm-gateway',
        tags=['LLM gateway'],
        dependencies=[Depends(refuse_sandbox_credentials)],
    )

    @router.get('', response_model=GatewayConfigurationResponse)
    async def get_gateway_configuration(
        org_id: UUID, caller_id: str = Depends(manage_credentials)
    ) -> GatewayConfigurationResponse:
        """The org's own gateway configuration."""
        configuration = await admin.get_configuration(org_id)
        if configuration is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, detail={'error': 'gateway_not_configured'}
            )
        return GatewayConfigurationResponse.of(configuration)

    @router.put('', response_model=GatewayConfigurationResponse)
    async def set_gateway_configuration(
        org_id: UUID,
        body: GatewayConfigurationRequest,
        caller_id: str = Depends(manage_gateway),
        transport: httpx.AsyncBaseTransport | None = Depends(gateway_transport),
    ) -> GatewayConfigurationResponse:
        """Saves the org's gateway configuration. Switching it on probes the gateway
        first and answers 422 if the probe fails."""
        with _as_http_errors():
            configuration = await admin.set_configuration(
                org_id,
                kind=body.kind,
                gateway_id=body.gateway_id,
                config=body.config,
                enabled=body.enabled,
                actor=_actor(caller_id),
                transport=transport,
            )
        return GatewayConfigurationResponse.of(configuration)

    @router.post('/probe', response_model=ProbeResult)
    async def probe_gateway_configuration(
        org_id: UUID,
        body: GatewayProbeRequest,
        caller_id: str = Depends(manage_gateway),
        transport: httpx.AsyncBaseTransport | None = Depends(gateway_transport),
    ) -> ProbeResult:
        """Probes a proposed configuration without saving it."""
        with _as_http_errors():
            return await admin.probe_configuration(
                org_id,
                kind=body.kind,
                gateway_id='probe',
                config=body.config,
                transport=transport,
            )

    @router.get('/credentials', response_model=list[MemberCredentialStatus])
    async def list_member_credentials(
        org_id: UUID, caller_id: str = Depends(manage_credentials)
    ) -> list[MemberCredentialStatus]:
        """Masked status of every member's key: fingerprint, versions, grants."""
        return [
            MemberCredentialStatus(**row)
            for row in await admin.list_credentials(org_id)
        ]

    @router.post('/credentials/validate', response_model=list[MemberCredentialCheck])
    async def validate_member_credentials(
        org_id: UUID,
        caller_id: str = Depends(manage_credentials),
        transport: httpx.AsyncBaseTransport | None = Depends(gateway_transport),
    ) -> list[MemberCredentialCheck]:
        """Checks every stored key against the gateway and reports each member."""
        with _as_http_errors():
            checks = await admin.check_credentials(org_id, transport=transport)
        return [
            MemberCredentialCheck(
                user_id=c.user_id,
                fingerprint=c.fingerprint,
                enabled=c.enabled,
                ok=c.result.ok,
                detail=c.result.detail,
                unavailable_models=list(c.result.unavailable_models),
            )
            for c in checks
        ]

    @router.put('/credentials/{user_id}', response_model=SetCredentialResponse)
    async def set_member_credential(
        org_id: UUID,
        user_id: UUID,
        body: SetCredentialRequest,
        caller_id: str = Depends(manage_credentials),
        transport: httpx.AsyncBaseTransport | None = Depends(gateway_transport),
    ) -> SetCredentialResponse:
        """Sets or rotates one member's key. The key is checked against the gateway
        before it is saved; a refused key or an unusable granted model answers 422."""
        with _as_http_errors():
            version = await admin.set_credential(
                org_id,
                user_id,
                body.key.get_secret_value(),
                body.models,
                _actor(caller_id),
                transport=transport,
            )
        return SetCredentialResponse(user_id=user_id, credential_version=version)

    @router.patch('/credentials/{user_id}', response_model=CredentialEnabledResponse)
    async def set_member_credential_enabled(
        org_id: UUID,
        user_id: UUID,
        body: CredentialEnabledRequest,
        caller_id: str = Depends(manage_credentials),
    ) -> CredentialEnabledResponse:
        """Enables or disables one member's key. Disabling revokes the member's
        outstanding inference tokens."""
        with _as_http_errors():
            version = await admin.set_credential_enabled(
                org_id, user_id, body.enabled, _actor(caller_id)
            )
        return CredentialEnabledResponse(
            user_id=user_id, enabled=body.enabled, policy_version=version
        )

    @router.delete('/credentials/{user_id}', status_code=status.HTTP_204_NO_CONTENT)
    async def remove_member_credential(
        org_id: UUID,
        user_id: UUID,
        caller_id: str = Depends(manage_credentials),
    ) -> Response:
        """Removes one member's key. The key is not revoked at the gateway."""
        with _as_http_errors():
            await admin.remove_credential(org_id, user_id, _actor(caller_id))
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router
