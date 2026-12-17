"""Signed credentials that identify a sandbox, its owner and what it may do.

Two kinds share one audience and differ in ``kind``:

* ``callback``: held by the agent server and presented as ``X-Callback-Key`` on
  the webhook routes. It is minted once, when the sandbox starts.
* ``agent``: handed to the agent as ``OPENHANDS_API_KEY`` and presented as a
  bearer token on the user API. It is minted at every conversation launch and
  resume, and carries the sandbox's permission level.

A token never authenticates on its own: the sandbox row must exist, belong to
the token's user, and be running.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

import jwt
from fastapi import HTTPException, status

from openhands.app_server.sandbox.sandbox_models import SandboxRecord
from openhands.app_server.services.jwt_service import JwtAudience, JwtService

FULL_ACCESS = 'full_access'

CALLBACK_TTL_ENV = 'SANDBOX_CALLBACK_TOKEN_TTL_SECONDS'
AGENT_TTL_ENV = 'SANDBOX_AGENT_TOKEN_TTL_SECONDS'
DEFAULT_CALLBACK_TTL = timedelta(days=365)
DEFAULT_AGENT_TTL = timedelta(days=14)


class SandboxJwtKind(StrEnum):
    CALLBACK = 'callback'
    AGENT = 'agent'


class SandboxJwtError(Exception):
    """The token is malformed, expired, forged, or of another kind."""


@dataclass(frozen=True)
class SandboxJwtClaims:
    sandbox_id: str
    user_id: str
    org_id: str | None
    level: str
    kind: SandboxJwtKind
    issued_at: int


def _ttl(env_name: str, default: timedelta) -> timedelta:
    raw = os.getenv(env_name)
    if raw is None:
        return default
    seconds = int(raw)
    if seconds <= 0:
        raise ValueError(f'{env_name} must be a positive number of seconds')
    return timedelta(seconds=seconds)


def looks_like_sandbox_jwt(token: str) -> bool:
    """Whether ``token`` has the shape of a JWT.

    API keys (``sk-oh-...``) and the random callback keys of earlier sandboxes
    (``secrets.token_urlsafe``) never contain a dot.
    """
    return token.count('.') == 2


def mint_sandbox_jwt(
    jwt_service: JwtService,
    *,
    sandbox_id: str,
    user_id: str,
    org_id: str | None,
    level: str | None,
    kind: SandboxJwtKind,
) -> str:
    ttl = _ttl(
        CALLBACK_TTL_ENV if kind == SandboxJwtKind.CALLBACK else AGENT_TTL_ENV,
        DEFAULT_CALLBACK_TTL if kind == SandboxJwtKind.CALLBACK else DEFAULT_AGENT_TTL,
    )
    return jwt_service.create_jws_token(
        payload={
            'sub': user_id,
            'sandbox_id': sandbox_id,
            'org_id': org_id,
            'level': level or FULL_ACCESS,
            'kind': kind.value,
        },
        expires_in=ttl,
        audience=JwtAudience.SANDBOX_ACCESS,
    )


def verify_sandbox_jwt(
    jwt_service: JwtService, token: str, kind: SandboxJwtKind
) -> SandboxJwtClaims:
    """The claims of a valid token of ``kind``.

    Raises:
        SandboxJwtError: the token is invalid, expired, or of another kind.
    """
    try:
        payload = jwt_service.verify_jws_token(
            token, audience=JwtAudience.SANDBOX_ACCESS
        )
    except (ValueError, jwt.InvalidTokenError) as exc:
        raise SandboxJwtError('invalid token') from exc
    sandbox_id = payload.get('sandbox_id')
    user_id = payload.get('sub')
    level = payload.get('level')
    org_id = payload.get('org_id')
    if (
        payload.get('kind') != kind.value
        or not isinstance(sandbox_id, str)
        or not sandbox_id
        or not isinstance(user_id, str)
        or not user_id
        or not isinstance(level, str)
        or not (org_id is None or isinstance(org_id, str))
    ):
        raise SandboxJwtError('invalid claims')
    return SandboxJwtClaims(
        sandbox_id=sandbox_id,
        user_id=user_id,
        org_id=org_id,
        level=level,
        kind=kind,
        issued_at=int(payload['iat']),
    )


def require_callback_jwt_matches(
    jwt_service: JwtService, callback_key: str, record: SandboxRecord
) -> None:
    """Refuse a JWT-shaped callback key that does not belong to a running ``record``.

    ``record`` was found by the hash of ``callback_key``. A key that is not a
    JWT is one minted before these tokens existed: it has no claims to check
    and the hash match is all there is.

    Raises:
        HTTPException(401): the token is invalid or expired, was minted for
            another sandbox or user, or the sandbox is not running.
    """
    if not looks_like_sandbox_jwt(callback_key):
        return
    invalid = HTTPException(status.HTTP_401_UNAUTHORIZED, detail='Invalid callback key')
    try:
        claims = verify_sandbox_jwt(jwt_service, callback_key, SandboxJwtKind.CALLBACK)
    except SandboxJwtError as exc:
        raise invalid from exc
    if (
        claims.sandbox_id != record.id
        or claims.user_id != record.created_by_user_id
        or not record.running
    ):
        raise invalid
