"""Run the dedicated GitLab relay listener: ``python -m server.gitlab_relay``.

Proxy headers are always off, so the ASGI ``client`` is the direct socket
peer; TLS is required. Settings (environment):

- ``GITLAB_RELAY_TLS_CERT_FILE``, ``GITLAB_RELAY_TLS_KEY_FILE`` (required);
- ``GITLAB_RELAY_LISTEN_HOST`` (default ``0.0.0.0``);
- ``GITLAB_RELAY_LISTEN_PORT`` (default ``8443``).

The relay's own settings (``GITLAB_RELAY_ENABLED``,
``GITLAB_RELAY_DIRECT_LISTENER`` ...) and the Enterprise database settings
are read by the app, as on the web/API listener.
"""

from __future__ import annotations

import os
import sys
from typing import Any

APP = 'server.gitlab_relay.asgi:app'


class RelayListenerConfigError(ValueError):
    """The listener cannot start as configured."""


def uvicorn_options() -> dict[str, Any]:
    cert_file = os.getenv('GITLAB_RELAY_TLS_CERT_FILE', '').strip()
    key_file = os.getenv('GITLAB_RELAY_TLS_KEY_FILE', '').strip()
    if not cert_file or not key_file:
        raise RelayListenerConfigError(
            'GITLAB_RELAY_TLS_CERT_FILE and GITLAB_RELAY_TLS_KEY_FILE are required'
        )
    raw_port = os.getenv('GITLAB_RELAY_LISTEN_PORT', '8443').strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise RelayListenerConfigError(
            'GITLAB_RELAY_LISTEN_PORT is not a port'
        ) from exc
    if not 0 < port < 65536:
        raise RelayListenerConfigError('GITLAB_RELAY_LISTEN_PORT is not a port')
    return {
        'host': os.getenv('GITLAB_RELAY_LISTEN_HOST', '0.0.0.0').strip() or '0.0.0.0',
        'port': port,
        'ssl_certfile': cert_file,
        'ssl_keyfile': key_file,
        # The ASGI client must be the socket peer: never rewritten from a header.
        'proxy_headers': False,
        'forwarded_allow_ips': '',
        'server_header': False,
        'ws': 'none',
        'lifespan': 'on',
    }


def main() -> int:
    import uvicorn

    try:
        options = uvicorn_options()
    except RelayListenerConfigError as exc:
        print(f'gitlab relay listener: {exc}', file=sys.stderr)
        return 2
    uvicorn.run(APP, **options)
    return 0


if __name__ == '__main__':
    sys.exit(main())
