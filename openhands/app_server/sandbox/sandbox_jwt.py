"""The signed token an agent uses to call the user API from its sandbox.

It is handed to the agent as ``OPENHANDS_API_KEY`` and presented as a bearer
token. It names the sandbox, its owner and the org, and carries the sandbox's
permission level. It is minted at every conversation launch and resume.

It carries a fingerprint of the sandbox's session API key hash, which has no
value while the sandbox is paused, stopped or deleted. A token therefore stops
working when the sandbox does. On the runtime API a resume replaces the session
key, so an old token stays dead. On OpenSandbox the key survives a pause with the
VM's memory, and so does the token. The callback key is not a token: it is a random key that
authenticates a sandbox to the webhook routes and never the user API.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta

import jwt

from openhands.app_server.sandbox.sandbox_store import hash_session_api_key
from openhands.app_server.services.jwt_service import JwtAudience, JwtService

FULL_ACCESS = 'full_access'

AGENT_TTL_ENV = 'SANDBOX_AGENT_TOKEN_TTL_SECONDS'
DEFAULT_AGENT_TTL = timedelta(days=14)

_FINGERPRINT_LENGTH = 32


class SandboxJwtError(Exception):
    """The token is malformed, expired, forged, or has the wrong claims."""


@dataclass(frozen=True)
class SandboxJwtClaims:
    sandbox_id: str
    user_id: str
    org_id: str | None
    level: str
    session_fingerprint: str
    issued_at: int


def _agent_ttl() -> timedelta:
    raw = os.getenv(AGENT_TTL_ENV)
    if raw is None:
        return DEFAULT_AGENT_TTL
    seconds = int(raw)
    if seconds <= 0:
        raise ValueError(f'{AGENT_TTL_ENV} must be a positive number of seconds')
    return timedelta(seconds=seconds)


def session_fingerprint(session_api_key_hash: str) -> str:
    """The part of a stored session key hash a token carries.

    A prefix of a hash reveals nothing that authenticates, and it changes
    whenever the sandbox gets a new session key.
    """
    return session_api_key_hash[:_FINGERPRINT_LENGTH]


def looks_like_sandbox_jwt(token: str) -> bool:
    """Whether ``token`` claims to be an agent token.

    Only routes the request: the audience is read without checking the
    signature, and ``verify_agent_token`` does the real check. Any other token
    (an API key, or a JWT for another purpose) is left to its own verifier.
    """
    if token.count('.') != 2:
        return False
    try:
        claims = jwt.decode(
            token,
            options={'verify_signature': False, 'verify_aud': False},
        )
    except jwt.InvalidTokenError:
        return False
    return claims.get('aud') == JwtAudience.SANDBOX_AGENT.value


def mint_agent_token(
    jwt_service: JwtService,
    *,
    sandbox_id: str,
    user_id: str,
    org_id: str | None,
    level: str | None,
    session_api_key: str,
) -> str:
    return jwt_service.create_jws_token(
        payload={
            'sub': user_id,
            'sandbox_id': sandbox_id,
            'org_id': org_id,
            'level': level or FULL_ACCESS,
            'skf': session_fingerprint(hash_session_api_key(session_api_key)),
        },
        expires_in=_agent_ttl(),
        audience=JwtAudience.SANDBOX_AGENT,
    )


def verify_agent_token(jwt_service: JwtService, token: str) -> SandboxJwtClaims:
    """The claims of a valid agent token.

    The signature, audience and expiry are checked here. Whether the sandbox
    still counts is for the caller to check against its row.

    Raises:
        SandboxJwtError: the token is invalid, expired, or has the wrong claims.
    """
    try:
        payload = jwt_service.verify_jws_token(
            token, audience=JwtAudience.SANDBOX_AGENT
        )
    except (ValueError, jwt.InvalidTokenError) as exc:
        raise SandboxJwtError('invalid token') from exc
    sandbox_id = payload.get('sandbox_id')
    user_id = payload.get('sub')
    level = payload.get('level')
    org_id = payload.get('org_id')
    fingerprint = payload.get('skf')
    if (
        not isinstance(sandbox_id, str)
        or not sandbox_id
        or not isinstance(user_id, str)
        or not user_id
        or not isinstance(level, str)
        or not isinstance(fingerprint, str)
        or not fingerprint
        or not (org_id is None or isinstance(org_id, str))
    ):
        raise SandboxJwtError('invalid claims')
    return SandboxJwtClaims(
        sandbox_id=sandbox_id,
        user_id=user_id,
        org_id=org_id,
        level=level,
        session_fingerprint=fingerprint,
        issued_at=int(payload['iat']),
    )
