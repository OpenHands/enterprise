"""
Service API routes for internal service-to-service communication.

This module provides endpoints for trusted internal services (e.g., automations service)
to perform privileged operations like creating API keys on behalf of users.

Authentication is via a shared secret (X-Service-API-Key header) configured
through the AUTOMATIONS_SERVICE_KEY environment variable.
"""

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, cast, get_args
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    field_validator,
    model_validator,
)

from openhands.app_server.app_conversation.live_status_app_conversation_service import (
    SECRET_LOOKUP_PATH,
)
from openhands.app_server.config import depends_jwt_service
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.utils.auth import secrets_equal
from openhands.app_server.utils.env_var_validation import validate_env_var_name
from openhands.app_server.utils.logger import openhands_logger as logger
from server.services.audit_service import record_service_audit_event
from server.services.secret_lookup_service import (
    CONSUMER_CLAIM,
    DEFAULT_TTL_SECONDS,
    MAX_NAMES,
    MAX_TTL_SECONDS,
    SecretLookupConsumer,
    SecretLookupKind,
    bind_gitlab_provider_target,
    is_active_org_member,
    resolve_secret_names,
    sandbox_secret_lookup_url,
    sign_secret_lookup,
    user_auth_for_org,
)
from storage.api_key_store import ApiKeyStore
from storage.instance_operational_settings import (
    AutomationPolicy,
    read_operational_settings,
)
from storage.org_member_store import OrgMemberStore
from storage.role_store import RoleStore
from storage.user_store import UserStore
from storage.worklog_store import WorklogStore

# Environment variable for the service API key
AUTOMATIONS_SERVICE_KEY = os.getenv('AUTOMATIONS_SERVICE_KEY', '').strip()

service_router = APIRouter(prefix='/api/service', tags=['Service'])


class CreateUserApiKeyRequest(BaseModel):
    """Request model for creating an API key on behalf of a user."""

    name: str  # Required - used to identify the key

    @field_validator('name')
    @classmethod
    def validate_name(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError('name is required and cannot be empty')
        return v.strip()


class CreateUserApiKeyResponse(BaseModel):
    """Response model for created API key."""

    key: str
    user_id: str
    org_id: str
    name: str


MembershipStatus = Literal['active', 'inactive', 'invited', 'disabled']


def _membership_status(
    stored: str | None, user_id: str, org_id: UUID
) -> MembershipStatus:
    """The membership status to report for a stored ``org_member.status``.

    NULL is ``active``. A value outside ``MembershipStatus`` is reported as
    ``inactive`` with a warning, so the Automation Service answers "not an
    active service account" instead of failing on a 500.
    """
    if stored is None:
        return 'active'
    if stored in get_args(MembershipStatus):
        return cast(MembershipStatus, stored)
    logger.warning(
        'service:membership_status_unknown',
        extra={'user_id': user_id, 'org_id': str(org_id), 'status': stored},
    )
    return 'inactive'


class OrgMemberInfoResponse(BaseModel):
    """Response model for the org membership endpoint."""

    user_id: str
    org_id: str
    account_type: Literal['human', 'service']
    role: str
    # ``disabled`` when the user is disabled or pending deletion; otherwise the
    # membership status (``active``, ``inactive`` or ``invited``).
    status: MembershipStatus


class ServiceInfoResponse(BaseModel):
    """Response model for service info endpoint."""

    service: str
    authenticated: bool


async def validate_service_api_key(
    x_service_api_key: str | None = Header(default=None, alias='X-Service-API-Key'),
) -> str:
    """
    Validate the service API key from the request header.

    Args:
        x_service_api_key: The service API key from the X-Service-API-Key header

    Returns:
        str: Service identifier for audit logging

    Raises:
        HTTPException: 401 if key is missing or invalid
        HTTPException: 503 if service auth is not configured
    """
    if not AUTOMATIONS_SERVICE_KEY:
        logger.warning(
            'Service authentication not configured (AUTOMATIONS_SERVICE_KEY not set)'
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Service authentication not configured',
        )

    if not x_service_api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='X-Service-API-Key header is required',
        )

    if not secrets_equal(x_service_api_key, AUTOMATIONS_SERVICE_KEY):
        logger.warning('Invalid service API key attempted')
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid service API key',
        )

    return 'automations-service'


@service_router.get(
    '/automation/runtime-policy',
    response_model=AutomationPolicy,
    response_model_exclude_none=True,
    dependencies=[Depends(validate_service_api_key)],
)
async def get_automation_runtime_policy() -> AutomationPolicy:
    settings = await read_operational_settings()
    return AutomationPolicy.model_validate(
        {key: settings[key] for key in AutomationPolicy.model_fields if key in settings}
    )


@service_router.get('/health')
async def service_health() -> dict:
    """Health check endpoint for the service API.

    This endpoint does not require authentication and can be used
    to verify the service routes are accessible.
    """
    return {
        'status': 'ok',
        'service_auth_configured': bool(AUTOMATIONS_SERVICE_KEY),
    }


@service_router.post('/users/{user_id}/orgs/{org_id}/api-keys')
async def get_or_create_api_key_for_user(
    user_id: str,
    org_id: UUID,
    request: CreateUserApiKeyRequest,
    x_service_api_key: str | None = Header(default=None, alias='X-Service-API-Key'),
) -> CreateUserApiKeyResponse:
    """
    Get or create an API key for a user on behalf of the automations service.

    If a key with the given name already exists for the user/org and is not expired,
    returns the existing key. Otherwise, creates a new key.

    The created/returned keys are system keys and are:
    - Not visible to the user in their API keys list
    - Not deletable by the user
    - Never expire

    Args:
        user_id: The user ID
        org_id: The organization ID
        request: Request body containing name (required)
        x_service_api_key: Service API key header for authentication

    Returns:
        CreateUserApiKeyResponse: The API key and metadata

    Raises:
        HTTPException: 401 if service key is invalid
        HTTPException: 404 if user not found
        HTTPException: 403 if user is disabled or pending deletion
        HTTPException: 403 if user is not a member of the specified org
    """
    # Validate service API key
    service_id = await validate_service_api_key(x_service_api_key)

    # Verify user exists. A user_id that is not a UUID cannot match a user.
    user_uuid: UUID | None
    try:
        user_uuid = UUID(user_id)
    except ValueError:
        user_uuid = None
    user = await UserStore.get_user_by_id(user_id) if user_uuid is not None else None
    if user_uuid is None or not user:
        logger.warning(
            'Service attempted to create key for non-existent user',
            extra={'user_id': user_id},
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'User {user_id} not found',
        )

    # Same rule as the membership endpoint's ``disabled`` status. A key minted
    # now would be valid again after the user is enabled.
    if user.is_disabled or user.deletion_pending:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f'User {user_id} is disabled',
        )

    # Verify user is a member of the specified org
    org_member = await OrgMemberStore.get_org_member(org_id, user_uuid)
    if not org_member:
        logger.warning(
            'Service attempted to create key for user not in org',
            extra={
                'user_id': user_id,
                'org_id': str(org_id),
            },
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f'User {user_id} is not a member of org {org_id}',
        )

    # Get or create the system API key
    api_key_store = ApiKeyStore.get_instance()

    try:
        # Canonical form: bearer auth and member removal match keys to
        # org_member rows by str(UUID).
        api_key = await api_key_store.get_or_create_system_api_key(
            user_id=str(user_uuid),
            org_id=org_id,
            name=request.name,
        )
    except Exception as e:
        logger.exception(
            'Failed to get or create system API key',
            extra={
                'user_id': user_id,
                'org_id': str(org_id),
            },
            stack_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to get or create API key',
        ) from e

    logger.info(
        'Service created API key for user',
        extra={
            'service_id': service_id,
            'user_id': user_id,
            'org_id': str(org_id),
            'key_name': request.name,
        },
    )

    return CreateUserApiKeyResponse(
        key=api_key,
        user_id=user_id,
        org_id=str(org_id),
        name=request.name,
    )


@service_router.get('/users/{user_id}/orgs/{org_id}/membership')
async def get_org_member_info(
    user_id: str,
    org_id: UUID,
    x_service_api_key: str | None = Header(default=None, alias='X-Service-API-Key'),
) -> OrgMemberInfoResponse:
    """
    Report whether a user is a member of an org, and what kind of account it is.

    The automations service calls this to tell service accounts from people and
    to check that a member is usable before it acts for them.

    Request:
        GET /api/service/users/{user_id}/orgs/{org_id}/membership
        Header ``X-Service-API-Key``: the shared service key.

    Response contract (200 JSON):
        user_id: str, the user id as given.
        org_id: str, the org id.
        account_type: ``"human"`` or ``"service"``.
        role: str, the org role name (``owner``, ``admin``, ``member`` or
            ``service_account``).
        status: ``"disabled"`` when the user is disabled or pending deletion.
            Otherwise the membership status: ``"active"``, ``"inactive"``
            (suspended) or ``"invited"``. A membership without a status is
            ``"active"``.

    Errors:
        401: the service key is missing or wrong.
        404: the user does not exist, ``user_id`` is not a UUID, or the user
            has no membership in the org. A client treats 404 as "not a member".
        503: service authentication is not configured.
    """
    await validate_service_api_key(x_service_api_key)

    # A user_id that is not a UUID cannot match a user.
    try:
        user_uuid = UUID(user_id)
    except ValueError:
        user_uuid = None
    user = await UserStore.get_user_by_id(user_id) if user_uuid is not None else None
    org_member = (
        await OrgMemberStore.get_org_member(org_id, user_uuid)
        if user is not None and user_uuid is not None
        else None
    )
    if user is None or org_member is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'User {user_id} is not a member of org {org_id}',
        )

    role = await RoleStore.get_role_by_id(org_member.role_id)
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Membership role not found',
        )

    return OrgMemberInfoResponse(
        user_id=str(user_uuid),
        org_id=str(org_id),
        account_type='service' if user.account_type == 'service' else 'human',
        role=role.name,
        status='disabled'
        if user.is_disabled or user.deletion_pending
        else _membership_status(org_member.status, str(user_uuid), org_id),
    )


@service_router.delete('/users/{user_id}/orgs/{org_id}/api-keys/{key_name}')
async def delete_user_api_key(
    user_id: str,
    org_id: UUID,
    key_name: str,
    x_service_api_key: str | None = Header(default=None, alias='X-Service-API-Key'),
) -> dict:
    """
    Delete a system API key created by the service.

    This endpoint allows the automations service to clean up API keys
    it previously created for users.

    Args:
        user_id: The user ID
        org_id: The organization ID
        key_name: The name of the key to delete (without __SYSTEM__: prefix)
        x_service_api_key: Service API key header for authentication

    Returns:
        dict: Success message

    Raises:
        HTTPException: 401 if service key is invalid
        HTTPException: 404 if key not found
    """
    # Validate service API key
    service_id = await validate_service_api_key(x_service_api_key)

    api_key_store = ApiKeyStore.get_instance()

    # Match the canonical str(UUID) that the mint endpoint stores.
    try:
        stored_user_id = str(UUID(user_id))
    except ValueError:
        stored_user_id = user_id

    # Delete the key by name (wrap with system key prefix since service creates system keys)
    system_key_name = api_key_store.make_system_key_name(key_name)
    success = await api_key_store.delete_api_key_by_name(
        user_id=stored_user_id,
        org_id=org_id,
        name=system_key_name,
        allow_system=True,
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'API key with name "{key_name}" not found for user {user_id} in org {org_id}',
        )

    logger.info(
        'Service deleted API key for user',
        extra={
            'service_id': service_id,
            'user_id': user_id,
            'org_id': str(org_id),
            'key_name': key_name,
        },
    )

    return {'message': 'API key deleted successfully'}


class SecretLookupsRequest(BaseModel):
    """Request body for ``POST .../secret-lookups``."""

    names: list[str] = Field(min_length=1, max_length=MAX_NAMES)
    ttl_seconds: int = Field(default=DEFAULT_TTL_SECONDS, ge=1, le=MAX_TTL_SECONDS)
    # Legacy request metadata retained for compatibility with callers.
    purpose: str | None = Field(default=None, max_length=64)
    automation_id: str | None = Field(default=None, max_length=64)
    # Who will redeem GitLab provider references (OHE-4328): the automations
    # service itself, or the agent server of ``sandbox_id``. Without it,
    # references are unbound and keep the existing GitLab policy.
    automation_consumer: SecretLookupConsumer | None = None
    sandbox_id: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator('names')
    @classmethod
    def validate_names(cls, names: list[str]) -> list[str]:
        for name in names:
            validate_env_var_name(name, field_name='secret name')
        return list(dict.fromkeys(names))

    @model_validator(mode='after')
    def validate_consumer(self) -> 'SecretLookupsRequest':
        if (self.automation_consumer == 'sandbox') != (self.sandbox_id is not None):
            raise ValueError(
                'sandbox_id is required with automation_consumer "sandbox" '
                'and not allowed otherwise'
            )
        return self


class SecretLookupReference(BaseModel):
    """A reference to one secret: send ``headers`` to the lookup URL."""

    kind: SecretLookupKind
    provider: str | None = None
    # Set only on a reference bound to its redeemer (OHE-4328).
    consumer: SecretLookupConsumer | None = None
    headers: dict[str, str]


class SecretLookupsResponse(BaseModel):
    """Lookup references for the names that resolve; never a secret value."""

    lookup_url: str
    lookup_path: str
    expires_at: datetime
    secrets: dict[str, SecretLookupReference]
    missing: list[str]
    # Echoes ``automation_consumer``: this server understood the binding. A
    # server that predates it omits the field, and its references are unbound.
    consumer_binding: SecretLookupConsumer | None = None


jwt_dependency = depends_jwt_service()


@service_router.post('/users/{user_id}/orgs/{org_id}/secret-lookups')
async def create_secret_lookups(
    user_id: str,
    org_id: UUID,
    request: SecretLookupsRequest,
    x_service_api_key: str | None = Header(default=None, alias='X-Service-API-Key'),
    jwt_service: JwtService = jwt_dependency,
) -> SecretLookupsResponse:
    """
    Short-lived lookup references for a member's git tokens and custom secrets.

    The automations service passes them to the SDK as ``LookupSecret``s when it
    fetches a plugin from a private repository for the identity an automation
    runs as. Each reference is a JWS (audience ``SECRET_LOOKUP``) that names
    one secret of ``user_id`` in ``org_id``; ``GET /api/v1/webhooks/secrets``
    trades it for the current value until it expires. No value is returned.

    Names resolve as in a conversation of that principal in ``org_id``: a
    linked OAuth v2 provider's named secret, ``<PROVIDER_TYPE>_TOKEN`` for a
    connected provider, then the personal and org-shared custom secrets of the
    org. The sandbox's lowercase ``<provider>_token`` also names the provider
    token, unless a custom secret has that exact name. Names that resolve to
    nothing are listed in ``missing``.

    With ``automation_consumer``, each provider-backed GitLab reference (a
    GitLab provider type or a GitLab named OAuth secret) is also signed with
    its redeemer (OHE-4328): ``service`` must present the service key when it
    redeems, ``sandbox`` the callback key of ``sandbox_id`` (its session key if
    the sandbox has no callback key). Other references are signed as before.

    Errors:
        401: the service key is missing or wrong.
        404: the user does not exist or is disabled, or is not an active member
            of the org.
        503: service authentication is not configured, or sandboxes have no
            URL to reach the lookup endpoint.
    """
    await validate_service_api_key(x_service_api_key)

    # Only an active membership of an active user gets references, and the
    # lookup handler checks the same rule again for each redemption. A missing
    # user is not provisioned here.
    if not await is_active_org_member(user_id, org_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'User {user_id} is not an active member of org {org_id}',
        )
    user_uuid = UUID(user_id)

    lookup_url = sandbox_secret_lookup_url()
    if lookup_url is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                'Secret lookups are unavailable: sandboxes have no URL to reach '
                'this server (configure WEB_HOST or OH_SANDBOX_WEB_URL)'
            ),
        )

    principal_id = str(user_uuid)
    user_auth = await user_auth_for_org(principal_id, org_id)
    targets, missing = await resolve_secret_names(user_auth, request.names)
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=request.ttl_seconds)
    consumer = request.automation_consumer
    references: dict[str, SecretLookupReference] = {}
    bound_count = 0
    for name, target in targets.items():
        signed = await bind_gitlab_provider_target(
            target, consumer, sandbox_id=request.sandbox_id
        )
        is_bound = CONSUMER_CLAIM in signed.claims
        if is_bound:
            bound_count += 1
        references[name] = SecretLookupReference(
            kind=target.kind,
            provider=target.provider,
            consumer=consumer if is_bound else None,
            headers={
                'X-Access-Token': sign_secret_lookup(
                    jwt_service,
                    user_id=principal_id,
                    org_id=org_id,
                    target=signed,
                    ttl_seconds=request.ttl_seconds,
                )
            },
        )

    logger.info(
        'service:secret_lookups_signed',
        extra={
            'user_id': principal_id,
            'org_id': str(org_id),
            'secret_count': len(references),
            'missing_count': len(missing),
            'bound_count': bound_count,
        },
    )

    return SecretLookupsResponse(
        lookup_url=lookup_url,
        lookup_path=SECRET_LOOKUP_PATH,
        expires_at=expires_at,
        secrets=references,
        missing=missing,
        consumer_binding=consumer,
    )


@service_router.post(
    '/orgs/{org_id}/factories/{factory_id}/deleted',
    status_code=status.HTTP_204_NO_CONTENT,
)
async def factory_deleted(
    org_id: UUID,
    factory_id: UUID,
    x_service_api_key: str | None = Header(default=None, alias='X-Service-API-Key'),
) -> None:
    """Remove what Enterprise keeps for a deleted factory (its worklogs and entries).

    The automation service calls this after it deletes a factory. It is
    idempotent and, unlike every worklog route, not license-gated, so cleanup
    always works.
    """
    await validate_service_api_key(x_service_api_key)
    removed = await WorklogStore().purge_factory(org_id, factory_id)
    logger.info(
        'service:factory_deleted',
        extra={
            'org_id': str(org_id),
            'factory_id': str(factory_id),
            'worklogs_removed': removed,
        },
    )


class ServiceAuditEventChange(BaseModel):
    """One changed field of the target, by name."""

    field: str
    # Stored only for a field that may show its values
    # (``_VALUE_FIELDS`` in ``server/services/audit_service.py``).
    old: Any = None
    new: Any = None


class ServiceAuditEventRequest(BaseModel):
    """Request body for ``POST /audit-events``: one change the caller made."""

    # The caller's own ID of the event. Sending it again records nothing more.
    event_id: UUID
    # When the change was made, which is earlier than this request.
    occurred_at: AwareDatetime
    org_id: UUID
    action: str = Field(min_length=1, max_length=64)
    category: str = Field(min_length=1, max_length=32)
    # The user who made the change. For a change that no user made,
    # ``actor_type`` says what did.
    actor_user_id: UUID | None = None
    actor_type: Literal['system', 'git_sync'] | None = None
    target_type: str = Field(min_length=1, max_length=64)
    target_id: str
    target_name: str | None = None
    changes: list[ServiceAuditEventChange] = Field(default_factory=list)

    @model_validator(mode='after')
    def validate_actor(self) -> 'ServiceAuditEventRequest':
        if (self.actor_user_id is None) == (self.actor_type is None):
            raise ValueError('send either actor_user_id or actor_type, not both')
        return self


@service_router.post('/audit-events', status_code=status.HTTP_204_NO_CONTENT)
async def record_audit_event_for_service(
    body: ServiceAuditEventRequest,
    service_id: str = Depends(validate_service_api_key),
) -> None:
    """Record a change the calling service made, in the organization's Audit Log.

    The automations service calls this for every change to an automation. The
    event's ``source`` is the calling service. Its actor is read from
    ``actor_user_id``: the email address, the role in the organization and
    whether it is a service account. The event has no IP address.

    The rule of every audit event holds: ``old`` and ``new`` are stored only
    for a field that may show its values, and any other field by name.

    Idempotent on ``event_id``, so the caller sends an event again until it
    gets 204.

    Errors:
        401: the service key is missing or wrong.
        422: the event is not valid. Sending it again does not help.
        503: service authentication is not configured.
    """
    await record_service_audit_event(
        source=service_id,
        event_id=body.event_id,
        occurred_at=body.occurred_at,
        org_id=body.org_id,
        action=body.action,
        category=body.category,
        actor_user_id=body.actor_user_id,
        actor_type=body.actor_type,
        target_type=body.target_type,
        target_id=body.target_id,
        target_name=body.target_name,
        changes=[change.model_dump() for change in body.changes],
    )
