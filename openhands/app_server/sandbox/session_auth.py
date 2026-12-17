"""Shared session-key authentication for sandbox-scoped endpoints.

Both the sandbox router and the user router need to validate
``X-Session-API-Key`` headers.  This module centralises that logic so
it lives in exactly one place.

The ``InjectorState`` + ``ADMIN`` pattern used here is established in
``webhook_router.py`` — the sandbox service requires an admin context to
look up sandboxes across all users by session key, but the session key
itself acts as the proof of access.

Security Note:
    Session API keys are only valid while the sandbox is RUNNING. This prevents
    leaked keys from being used to access secrets after a sandbox has been
    paused, stopped, or deleted. See validate_session_key() for enforcement.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import timedelta
from typing import TYPE_CHECKING

import jwt
from fastapi import HTTPException, status

from openhands.app_server.config import (
    get_global_config,
    get_jwt_service,
    get_sandbox_service,
)
from openhands.app_server.config_api.config_models import AppMode
from openhands.app_server.sandbox.sandbox_jwt import (
    FULL_ACCESS,
    SandboxJwtClaims,
    SandboxJwtError,
    SandboxJwtKind,
    require_callback_jwt_matches,
    verify_sandbox_jwt,
)
from openhands.app_server.sandbox.sandbox_models import (
    SandboxInfo,
    SandboxRecord,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_store import CALLBACK_KEY_HEADER
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.services.jwt_service import JwtAudience, JwtService
from openhands.app_server.user.specifiy_user_context import ADMIN, USER_CONTEXT_ATTR

if TYPE_CHECKING:
    from openhands.app_server.sandbox.sandbox_service import SandboxService
    from openhands.app_server.user.user_context import UserContext

_logger = logging.getLogger(__name__)


def _require_owner(sandbox: SandboxInfo | SandboxRecord) -> None:
    if not sandbox.created_by_user_id:
        if get_global_config().app_mode == AppMode.SAAS:
            _logger.error(
                'Sandbox had no user specified',
                extra={'sandbox_id': sandbox.id},
            )
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                detail='Sandbox had no user specified',
            )


def _require_running_with_owner(sandbox_info: SandboxInfo) -> SandboxInfo:
    # Security: Reject sandbox credentials for non-running sandboxes.
    # This prevents leaked keys from being used to access secrets after
    # the sandbox has been paused, stopped, or deleted.
    if sandbox_info.status != SandboxStatus.RUNNING:
        _logger.warning(
            'Sandbox credential rejected for non-running sandbox',
            extra={
                'sandbox_id': sandbox_info.id,
                'status': sandbox_info.status.value,
            },
        )
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail='Sandbox is not running',
        )

    _require_owner(sandbox_info)
    return sandbox_info


async def validate_session_key(session_api_key: str | None) -> SandboxInfo:
    """Validate an ``X-Session-API-Key`` and return the associated sandbox.

    Security:
        This function enforces that session API keys are only valid for RUNNING
        sandboxes. This is a critical security measure to prevent leaked keys
        from being used to access user secrets after a sandbox has been paused,
        stopped, or deleted.

    Raises:
        HTTPException(401): if the key is missing or does not map to a sandbox.
        HTTPException(401): if the sandbox is not in RUNNING state.
        HTTPException(401): in SAAS mode if the sandbox has no owning user.
    """
    if not session_api_key:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail='X-Session-API-Key header is required',
        )

    # The sandbox service is scoped to users. To look up a sandbox by session
    # key (which could belong to *any* user) we need an admin context.  This
    # is the same pattern used in webhook_router.valid_sandbox().
    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)

    async with get_sandbox_service(state) as sandbox_service:
        sandbox_info = await sandbox_service.get_sandbox_by_session_api_key(
            session_api_key
        )

    if sandbox_info is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, detail='Invalid session API key'
        )

    return _require_running_with_owner(sandbox_info)


async def validate_session_key_ownership(
    user_context: UserContext,
    session_api_key: str | None,
) -> None:
    """Validate session key and verify it belongs to a sandbox owned by the caller.

    This combines session key validation with ownership verification, ensuring
    the session key is valid AND belongs to a sandbox owned by the authenticated user.

    Args:
        user_context: The authenticated user's context.
        session_api_key: The session API key to validate.

    Raises:
        HTTPException(401): if the key is missing, invalid, or user cannot be determined.
        HTTPException(403): if the sandbox is owned by a different user.
    """
    sandbox_info = await validate_session_key(session_api_key)

    # Verify the sandbox is owned by the authenticated user.
    caller_id = await user_context.get_user_id()
    if not caller_id:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail='Cannot determine authenticated user',
        )

    if sandbox_info.created_by_user_id != caller_id:
        _logger.warning(
            'Session key user mismatch: sandbox owner=%s, caller=%s',
            sandbox_info.created_by_user_id,
            caller_id,
        )
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail='Session API key does not belong to the authenticated user',
        )


async def require_callback_key_claims(callback_key: str, record: SandboxRecord) -> None:
    """Check the claims of a callback key that is a signed token.

    ``record`` is the row the key's hash matched. See
    ``require_callback_jwt_matches``.
    """
    async with get_jwt_service(InjectorState()) as jwt_service:
        require_callback_jwt_matches(jwt_service, callback_key, record)


async def _authenticate_record(
    sandbox_service: SandboxService,
    callback_key: str | None,
    session_api_key: str | None,
) -> SandboxRecord:
    if not callback_key and not session_api_key:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail=f'{CALLBACK_KEY_HEADER} header is required',
        )

    if callback_key:
        record = await sandbox_service.get_sandbox_record_by_callback_key(callback_key)
        if record is None:
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED, detail='Invalid callback key'
            )
        await require_callback_key_claims(callback_key, record)
        return record

    assert session_api_key is not None
    record = await sandbox_service.get_sandbox_record_by_session_api_key(
        session_api_key
    )
    if record is None or record.has_callback_key:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, detail='Invalid session API key'
        )
    _logger.info(
        'sandbox_auth:legacy_session_key_auth', extra={'sandbox_id': record.id}
    )
    return record


async def validate_sandbox_record_credentials(
    callback_key: str | None,
    session_api_key: str | None,
) -> SandboxRecord:
    """Authenticate a call made by a sandbox itself, from the database only.

    The sandbox presents the callback key it was started with
    (``X-Callback-Key``). A sandbox without one still presents its session key,
    which is a deprecated path that goes away once every sandbox has a callback
    key. A sandbox that has a callback key never authenticates with its session
    key, and the callback key is never accepted as a session key. When both
    arrive the callback key decides: a wrong one is not rescued by the session
    key.

    This makes no Runtime API call and does not check that the sandbox is
    RUNNING. Use it for high-volume routes that must not depend on the Runtime
    API; use ``validate_sandbox_credentials`` for routes that return secrets.

    It proves which sandbox is calling and nothing else. It sets no user
    context, so a route that needs one builds it from the returned record.

    Raises:
        HTTPException(401): if no credential is given, the credential is
            invalid, or (in SAAS mode) the sandbox has no owning user.
    """
    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)

    async with get_sandbox_service(state) as sandbox_service:
        record = await _authenticate_record(
            sandbox_service, callback_key, session_api_key
        )

    _require_owner(record)
    return record


async def validate_sandbox_credentials(
    callback_key: str | None,
    session_api_key: str | None,
) -> SandboxInfo:
    """Authenticate a call made by a sandbox itself and require it to be RUNNING.

    Same credential rules as ``validate_sandbox_record_credentials``, then loads
    the sandbox's live state and returns the same ``SandboxInfo`` as
    ``validate_session_key``.

    Cost: one Runtime API call (``GET /sessions/{id}``) and one extra database
    read per request. If the Runtime API fails the sandbox reads as not running
    and the request gets a 401. Use it for routes that return secrets, where
    that cost is already paid today; do not use it for high-volume routes.

    Raises:
        HTTPException(401): if no credential is given, the credential is
            invalid, the sandbox is not RUNNING, or (in SAAS mode) it has no
            owning user.
    """
    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)

    async with get_sandbox_service(state) as sandbox_service:
        record = await _authenticate_record(
            sandbox_service, callback_key, session_api_key
        )
        sandbox_info = await sandbox_service.get_sandbox(record.id)

    if sandbox_info is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, detail='Invalid sandbox credentials'
        )

    return _require_running_with_owner(sandbox_info)


async def validate_sandbox_or_client_credentials(
    callback_key: str | None,
    session_api_key: str | None,
) -> SandboxInfo:
    """Authenticate a sandbox's own call, or a client's call with the session key.

    The callback key (``X-Callback-Key``) goes through
    ``validate_sandbox_credentials``. Without one, the session key is checked as
    ``validate_session_key`` does, even for a sandbox that has a callback key.
    A client outside the sandbox (the SDK's ``workspace.get_secrets()``) holds
    the plaintext session key from the app API, and a sandbox's stored headers
    may still name the session key until they are re-sent on resume. The
    callback key decides when both arrive.
    """
    if callback_key:
        return await validate_sandbox_credentials(callback_key, None)
    return await validate_session_key(session_api_key)


async def validate_sandbox_refresh_credentials(
    callback_key: str | None,
    session_api_key: str | None,
) -> SandboxInfo:
    """Authenticate a sandbox's LLM credential refresh call.

    ``OH_LLM_API_KEY_REFRESH_HEADERS`` still names the session key for sandboxes
    that have one, so those keep refreshing until the header value moves to the
    callback key. See ``validate_sandbox_or_client_credentials``.
    """
    return await validate_sandbox_or_client_credentials(callback_key, session_api_key)


def session_key_fingerprint(session_api_key: str) -> str:
    """Identify one session key inside a signed token without revealing it.

    The key rotates on resume, so a token that carries this stops working then.
    """
    return hashlib.sha256(f'sandbox-token:{session_api_key}'.encode()).hexdigest()[:32]


def mint_sandbox_access_token(
    jwt_service: JwtService,
    sandbox: SandboxInfo,
    audience: JwtAudience,
    expires_in: timedelta,
) -> str:
    """Sign a token that lets a sandbox call back as itself, for one purpose.

    For a call Enterprise has to configure inside the sandbox, where it may not
    put the plaintext session key. The token works for ``audience`` only and
    only while ``sandbox`` is RUNNING with the session key it has now.
    """
    assert sandbox.session_api_key
    return jwt_service.create_jws_token(
        payload={
            'sandbox_id': sandbox.id,
            'session_key': session_key_fingerprint(sandbox.session_api_key),
        },
        expires_in=expires_in,
        audience=audience,
    )


async def validate_sandbox_access_token(
    access_token: str,
    jwt_service: JwtService,
    audience: JwtAudience,
) -> SandboxInfo:
    """Authenticate a call that carries a token from ``mint_sandbox_access_token``.

    Raises:
        HTTPException(401): if the token is invalid, expired, or minted for
            another purpose; or the sandbox is gone, not RUNNING, has a session
            key other than the one the token was minted for (it was resumed),
            or (in SAAS mode) has no owning user.
    """
    invalid = HTTPException(status.HTTP_401_UNAUTHORIZED, detail='Invalid access token')
    try:
        payload = jwt_service.verify_jws_token(access_token, audience=audience)
    except (ValueError, jwt.InvalidTokenError) as exc:
        raise invalid from exc
    sandbox_id = payload.get('sandbox_id')
    if not isinstance(sandbox_id, str) or not sandbox_id:
        raise invalid

    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)
    async with get_sandbox_service(state) as sandbox_service:
        sandbox_info = await sandbox_service.get_sandbox(sandbox_id)
    if sandbox_info is None or not sandbox_info.session_api_key:
        raise invalid
    if not secrets.compare_digest(
        str(payload.get('session_key')),
        session_key_fingerprint(sandbox_info.session_api_key),
    ):
        raise invalid
    return _require_running_with_owner(sandbox_info)


async def validate_agent_jwt(token: str) -> tuple[SandboxJwtClaims, SandboxRecord]:
    """Authenticate the agent token a sandbox's agent presents as a bearer token.

    The signature and expiry say who minted it. The database says whether it
    still counts: the sandbox must exist, belong to the token's user, be
    running, and still hold the access level the token carries.

    Raises:
        HTTPException(401): for any of those failing.
    """
    invalid = HTTPException(
        status.HTTP_401_UNAUTHORIZED, detail='Invalid sandbox token'
    )
    async with get_jwt_service(InjectorState()) as jwt_service:
        try:
            claims = verify_sandbox_jwt(jwt_service, token, SandboxJwtKind.AGENT)
        except SandboxJwtError as exc:
            raise invalid from exc

    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)
    async with get_sandbox_service(state) as sandbox_service:
        record = await sandbox_service.get_sandbox_record(claims.sandbox_id)

    if (
        record is None
        or not record.running
        or record.created_by_user_id != claims.user_id
        or (record.sandbox_permission_level or FULL_ACCESS) != claims.level
    ):
        _logger.warning(
            'Sandbox agent token rejected',
            extra={'sandbox_id': claims.sandbox_id, 'user_id': claims.user_id},
        )
        raise invalid
    return claims, record
