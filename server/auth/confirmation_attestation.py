"""App Server attestation for managed tool-confirmation decisions.

When a conversation runs in managed confirmation mode, the agent server accepts
an explicit decision only with an ``X-Confirmation-Attestation`` header: a
compact JWS (ES256) signed with the App Server's private P-256 key, whose
``kid`` names a key in the agent server's public JWKS
(``OH_CONFIRMATION_ATTESTATION_JWKS``). The browser holds the sandbox session
key but never this private key, so it cannot decide around the App Server.

Claims, exactly: ``conversation_id`` (canonical UUID string), ``request_id``,
``accept`` (bool), ``client_decision_id`` (the submission row's UUID) and
``exp`` (integer, a short TTL, at most 300 seconds ahead). One token is minted
per forwarding attempt.

Optional claim ``actions_sha256``: present only when the agent server's own
confirmation record for this request carries ``actions_digest`` (SDK v13
recovery: the SHA-256, 64 lowercase hex characters, of the exact ordered
action batch). It is copied from the verified runtime state, never from the
caller, and binds the decision to that batch. An agent server that does not
emit the field never receives the claim.

Configuration (App Server secret configuration only):

* ``CONFIRMATION_ATTESTATION_PRIVATE_KEY``: PKCS#8 or SEC1 PEM of a P-256
  private key; ``\\n`` escapes are accepted like ``GITHUB_APP_PRIVATE_KEY``.
* ``CONFIRMATION_ATTESTATION_KEY_ID``: the ``kid`` of the matching public key.

Neither name matches an auto-forwarded sandbox prefix, and both are removed
from every agent-server launch environment (``APP_SERVER_ONLY_ENV_VARS``).
Absent configuration disables managed decisions; invalid configuration is
logged (without key material) and also disables them. Nothing falls back to an
unsigned request.
"""

from __future__ import annotations

import functools
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, TypeGuard
from uuid import UUID

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm

logger = logging.getLogger(__name__)

CONFIRMATION_ATTESTATION_HEADER = 'X-Confirmation-Attestation'
PRIVATE_KEY_ENV = 'CONFIRMATION_ATTESTATION_PRIVATE_KEY'
KEY_ID_ENV = 'CONFIRMATION_ATTESTATION_KEY_ID'
ALGORITHM = 'ES256'
DEFAULT_TTL_SECONDS = 60
MAX_TTL_SECONDS = 300
CLAIM_NAMES = frozenset(
    {'conversation_id', 'request_id', 'accept', 'client_decision_id', 'exp'}
)
ACTIONS_SHA256_CLAIM = 'actions_sha256'
OPTIONAL_CLAIM_NAMES = frozenset({ACTIONS_SHA256_CLAIM})
# A SHA-256 as the SDK emits it: 64 lowercase hex characters, nothing else.
ACTIONS_SHA256_PATTERN = re.compile(r'^[0-9a-f]{64}$')


def is_actions_sha256(value: object) -> TypeGuard[str]:
    """Whether ``value`` is a well-formed action-batch digest."""
    if not isinstance(value, str):
        return False
    return ACTIONS_SHA256_PATTERN.fullmatch(value) is not None


_KEY_ID_PATTERN = re.compile(r'^[A-Za-z0-9._:-]{1,128}$')


class ConfirmationAttestationConfigError(ValueError):
    """The signer configuration is present but unusable. Never holds key data."""


@dataclass(frozen=True)
class ConfirmationAttestationSigner:
    key_id: str
    private_key: ec.EllipticCurvePrivateKey = field(repr=False)
    ttl_seconds: int = DEFAULT_TTL_SECONDS

    def __post_init__(self) -> None:
        if not isinstance(self.key_id, str) or not _KEY_ID_PATTERN.match(self.key_id):
            raise ConfirmationAttestationConfigError(
                'Attestation key id must be 1-128 characters of [A-Za-z0-9._:-]'
            )
        if not isinstance(self.private_key, ec.EllipticCurvePrivateKey) or not (
            isinstance(self.private_key.curve, ec.SECP256R1)
        ):
            raise ConfirmationAttestationConfigError(
                'Attestation key must be a P-256 (secp256r1) private key'
            )
        if (
            isinstance(self.ttl_seconds, bool)
            or not isinstance(self.ttl_seconds, int)
            or not 0 < self.ttl_seconds <= MAX_TTL_SECONDS
        ):
            raise ConfirmationAttestationConfigError(
                f'Attestation TTL must be 1-{MAX_TTL_SECONDS} seconds'
            )

    @classmethod
    def from_pem(
        cls, pem: str, key_id: str, ttl_seconds: int = DEFAULT_TTL_SECONDS
    ) -> ConfirmationAttestationSigner:
        try:
            key = serialization.load_pem_private_key(
                pem.replace('\\n', '\n').encode(), password=None
            )
        except (ValueError, TypeError, AttributeError):
            # The library message could quote input; do not pass it on.
            raise ConfirmationAttestationConfigError(
                'Attestation private key is not an unencrypted PEM private key'
            ) from None
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise ConfirmationAttestationConfigError(
                'Attestation key must be a P-256 (secp256r1) private key'
            )
        return cls(key_id=key_id, private_key=key, ttl_seconds=ttl_seconds)

    def sign(
        self,
        *,
        conversation_id: UUID,
        request_id: str,
        accept: bool,
        client_decision_id: UUID,
        actions_sha256: str | None = None,
        now: float | None = None,
    ) -> str:
        """A compact ES256 JWS binding exactly this decision.

        ``actions_sha256``, when given, must already be well formed; it is
        added as a claim. ``None`` (a runtime without action digests) leaves
        the claim set exactly as before.
        """
        if not isinstance(conversation_id, UUID) or not isinstance(
            client_decision_id, UUID
        ):
            raise TypeError('conversation_id and client_decision_id must be UUIDs')
        if not isinstance(accept, bool):
            raise TypeError('accept must be a bool')
        if not isinstance(request_id, str) or not request_id:
            raise ValueError('request_id must be a non-empty string')
        if actions_sha256 is not None and not is_actions_sha256(actions_sha256):
            raise ValueError('actions_sha256 must be 64 lowercase hex characters')
        issued = time.time() if now is None else now
        claims: dict[str, Any] = {
            'conversation_id': str(conversation_id),
            'request_id': request_id,
            'accept': accept,
            'client_decision_id': str(client_decision_id),
            'exp': int(issued) + self.ttl_seconds,
        }
        if actions_sha256 is not None:
            claims[ACTIONS_SHA256_CLAIM] = actions_sha256
        return jwt.encode(
            claims,
            self.private_key,
            algorithm=ALGORITHM,
            headers={'kid': self.key_id},
        )

    def public_jwk(self) -> dict[str, Any]:
        """The public JWK for the agent server's JWKS (no private part)."""
        jwk = ECAlgorithm.to_jwk(self.private_key.public_key(), as_dict=True)
        jwk.pop('d', None)
        return {**jwk, 'kid': self.key_id, 'alg': ALGORITHM, 'use': 'sig'}

    def public_jwks(self) -> dict[str, Any]:
        return {'keys': [self.public_jwk()]}


def load_signer_from_env(
    environ: dict[str, str] | None = None,
) -> ConfirmationAttestationSigner | None:
    """The configured signer, ``None`` when unconfigured.

    Raises ``ConfirmationAttestationConfigError`` when only one setting is
    present or a setting is invalid.
    """
    env = os.environ if environ is None else environ
    pem = (env.get(PRIVATE_KEY_ENV) or '').strip()
    key_id = (env.get(KEY_ID_ENV) or '').strip()
    if not pem and not key_id:
        return None
    if not pem or not key_id:
        raise ConfirmationAttestationConfigError(
            f'Set both {PRIVATE_KEY_ENV} and {KEY_ID_ENV}, or neither'
        )
    return ConfirmationAttestationSigner.from_pem(pem, key_id)


@functools.cache
def get_confirmation_attestation_signer() -> ConfirmationAttestationSigner | None:
    """The process-wide signer; ``None`` (managed decisions off) when absent or
    invalid. Invalid configuration is logged once, without key material."""
    try:
        signer = load_signer_from_env()
    except ConfirmationAttestationConfigError as e:
        logger.error(
            'confirmation_attestation_config_invalid', extra={'reason': str(e)}
        )
        return None
    if signer is None:
        logger.info('confirmation_attestation_not_configured')
    return signer
