"""Claim a dormant agent server: wait for it, then initialize it.

A template boots its agent server with this install's public key, and the app
signs a short-lived token for each ``POST /api/init``. So a template holds no
secret, and code running in one sandbox learns nothing that claims another.

The key pair is derived from the app's own secret (``JWT_SECRET``), so there is
nothing to store or configure. Print the settings a template boots with:

    python -m openhands.app_server.sandbox.agent_server_init
"""

import asyncio
import hashlib
import json
import logging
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

_logger = logging.getLogger(__name__)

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


async def wait_until_dormant(
    httpx_client: httpx.AsyncClient,
    agent_server_url: str,
    timeout_seconds: float,
    poll_interval: float,
    allow_initialized: bool = False,
) -> bool:
    """Poll ``GET /api/init`` until the agent server can be claimed.

    Returns True when it is dormant, and False when it is already initialized
    and ``allow_initialized`` is set. ``/ready`` cannot tell: it answers 200
    while the server is dormant. A proxy may answer 502 until the server is
    reachable, which is not fatal.
    """
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            response = await httpx_client.get(f'{agent_server_url}/api/init')
            if response.status_code == 200:
                state = response.json().get('state')
                if state == 'dormant':
                    return True
                if state == 'ready':
                    if allow_initialized:
                        return False
                    raise SandboxError(
                        f'Agent server at {agent_server_url} is already initialized'
                    )
        except (httpx.HTTPError, ValueError) as exc:
            _logger.debug(f'Waiting for {agent_server_url}: {exc}')
        if time.monotonic() >= deadline:
            raise SandboxError(
                f'Agent server at {agent_server_url} did not become ready '
                f'within {timeout_seconds}s'
            )
        await asyncio.sleep(poll_interval)


async def initialize_agent_server(
    httpx_client: httpx.AsyncClient,
    agent_server_url: str,
    body: dict[str, Any],
    jwt_service: JwtService,
    template: str,
    rebuild_hint: str = (
        f'Run `{TEMPLATE_SETTINGS_COMMAND}` on the app server and rebuild the '
        'template with the settings it prints.'
    ),
) -> None:
    """Send a dormant agent server its runtime config.

    ``template`` names the sandbox's template in an error, and ``rebuild_hint``
    says how to replace one that does not trust this app server.
    """
    url = f'{agent_server_url}/api/init'
    try:
        # A server from before public keys ignores the setting and lets anyone
        # initialize it. This body is not a valid init, so such a server
        # rejects it without leaving the dormant state.
        unsigned = await httpx_client.post(url, json=[])
        if unsigned.status_code != 401:
            raise SandboxError(
                f'{template} answered {unsigned.status_code} instead of 401 to an '
                'init call without a credential. Build it from an agent server '
                'image that supports public keys (1.67.0 or later).'
            )
        for key in init_signing_keys(jwt_service):
            response = await httpx_client.post(
                url, json=body, headers={'Authorization': f'Bearer {key.token()}'}
            )
            if response.status_code != 401:
                break
    except httpx.HTTPError as exc:
        raise SandboxError(
            f'Could not reach the agent server at {agent_server_url}'
        ) from exc
    if response.status_code == 200:
        return
    _logger.error(
        f'Agent server init at {agent_server_url} returned '
        f'{response.status_code}: {response.text}'
    )
    if response.status_code == 401:
        raise SandboxError(
            f"{template} was not built with this app server's public key. "
            f'{rebuild_hint}'
        )
    raise SandboxError(f'Failed to initialize the agent server at {agent_server_url}')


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
