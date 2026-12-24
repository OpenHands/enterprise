"""How the app proves itself to a dormant agent server on ``POST /api/init``.

A template boots its agent server with this install's public key, and the app
signs a one-minute token for each call. So a template holds no secret, and code
running in one sandbox learns nothing that claims another.

The key pair is derived from the app's own secret (``JWT_SECRET``), so there is
nothing to store or configure. Print the settings a template boots with:

    python -m openhands.app_server.sandbox.agent_server_init
"""

import hashlib
import json
import sys
import time
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from jwt.algorithms import OKPAlgorithm

from openhands.app_server.errors import SandboxError
from openhands.app_server.services.jwt_service import JwtService

# Templates outlive releases. Changing any of these locks the app out of every
# template already built.
INIT_KEY_INFO = b'openhands-agent-server-init-v1'
INIT_ISSUER = 'openhands'
INIT_AUDIENCE = 'openhands:dormant-agent-server'
INIT_SCOPE = 'init'

INIT_TOKEN_SECONDS = 60
# The sandbox's clock may be slightly behind the app's.
INIT_TOKEN_BACKDATE_SECONDS = 30

TEMPLATE_SETTINGS_COMMAND = 'python -m openhands.app_server.sandbox.agent_server_init'


@dataclass(frozen=True)
class InitSigningKey:
    """A key pair that signs init tokens."""

    private_key: Ed25519PrivateKey

    @property
    def kid(self) -> str:
        public_bytes = self.private_key.public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw
        )
        return hashlib.sha256(public_bytes).hexdigest()[:16]

    def token(self) -> str:
        now = int(time.time())
        return jwt.encode(
            {
                'iss': INIT_ISSUER,
                'aud': INIT_AUDIENCE,
                'scope': INIT_SCOPE,
                'nbf': now - INIT_TOKEN_BACKDATE_SECONDS,
                'exp': now + INIT_TOKEN_SECONDS,
            },
            self.private_key,
            algorithm='EdDSA',
            headers={'kid': self.kid},
        )

    def template_env(self) -> dict[str, str]:
        """The env that makes an agent server accept this key's tokens."""
        public_key = OKPAlgorithm.to_jwk(self.private_key.public_key(), as_dict=True)
        return {
            'OH_AUTH_PUBLIC_KEYS_0_KID': self.kid,
            'OH_AUTH_PUBLIC_KEYS_0_PUBLIC_KEY': json.dumps(
                public_key, separators=(',', ':')
            ),
            'OH_AUTH_PUBLIC_KEYS_0_ISSUER': INIT_ISSUER,
            'OH_AUTH_PUBLIC_KEYS_0_AUDIENCE': INIT_AUDIENCE,
            'OH_AUTH_PUBLIC_KEYS_0_SCOPES': json.dumps([INIT_SCOPE]),
        }


def init_signing_keys(jwt_service: JwtService) -> list[InitSigningKey]:
    """The app's init keys. New templates use the first.

    The rest come from earlier app secrets, for templates built before a
    rotation.
    """
    return [
        InitSigningKey(Ed25519PrivateKey.from_private_bytes(secret))
        for secret in jwt_service.derive_keys(INIT_KEY_INFO)
    ]


async def post_init(
    httpx_client: httpx.AsyncClient,
    agent_server_url: str,
    body: dict[str, Any],
    jwt_service: JwtService,
    init_api_key: str | None = None,
) -> httpx.Response:
    """Initialize a dormant agent server, and return its last answer.

    ``init_api_key`` is for a template built with an ``OH_SECRET_KEY`` instead
    of the public key. A 401 means the template accepts neither.
    """
    url = f'{agent_server_url}/api/init'
    await _require_locked(httpx_client, url)
    headers = {'X-Init-API-Key': init_api_key} if init_api_key else {}
    for key in init_signing_keys(jwt_service):
        response = await httpx_client.post(
            url,
            json=body,
            headers={**headers, 'Authorization': f'Bearer {key.token()}'},
        )
        if response.status_code != 401:
            break
    return response


async def _require_locked(httpx_client: httpx.AsyncClient, url: str) -> None:
    """Refuse an agent server that anyone could initialize.

    One from before public keys ignores the setting and serves init to
    everyone. The body is not a valid init, so an open server rejects it
    without leaving the dormant state.
    """
    response = await httpx_client.post(url, json=[])
    if response.status_code != 401:
        raise SandboxError(
            f'The agent server answered {response.status_code} instead of 401 to an '
            'init call without a credential. Build its template from an agent server '
            'image that supports public keys (1.67.0 or later).'
        )


def rejected_init_message(template: str, init_api_key_env: str) -> str:
    """What to do about a template that answered 401."""
    return (
        f"{template} does not accept this app server's init token. Run "
        f'`{TEMPLATE_SETTINGS_COMMAND}` on the app server and rebuild the template '
        f'with the settings it prints. For a template built with an OH_SECRET_KEY, '
        f'set {init_api_key_env} to that value.'
    )


def main() -> int:
    from openhands.app_server.config import get_global_config

    injector = get_global_config().jwt
    assert injector is not None
    for name, value in (
        init_signing_keys(injector.get_jwt_service())[0].template_env().items()
    ):
        print(f'{name}={value}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
