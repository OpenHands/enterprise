"""Let a running sandbox deliver what it still holds before its key is revoked."""

import asyncio
import logging
from typing import Any

import httpx

from openhands.app_server.utils.docker_utils import (
    replace_localhost_hostname_for_docker,
)

_logger = logging.getLogger(__name__)
UNLOAD_TIMEOUT_SECONDS = 10.0
_GRACE_SECONDS = 5.0


async def unload_sandbox_conversations(
    sandbox_id: str, runtime: dict[str, Any], httpx_client: httpx.AsyncClient
) -> None:
    """Ask the agent server to close its conversations and upload their journals.

    Best effort: an agent server without the endpoint, an error or a timeout is
    logged and never blocks the pause or delete that follows.
    """
    try:
        url = replace_localhost_hostname_for_docker(runtime['url']).rstrip('/')
        bound = UNLOAD_TIMEOUT_SECONDS + _GRACE_SECONDS
        # httpx limits each read, not the whole request.
        async with asyncio.timeout(bound):
            response = await httpx_client.post(
                f'{url}/api/conversations/unload',
                json={'timeout_seconds': UNLOAD_TIMEOUT_SECONDS},
                headers={'X-Session-API-Key': runtime['session_api_key']},
                timeout=bound,
            )
        if response.status_code in (404, 405):
            return
        response.raise_for_status()
        pending = response.json().get('trajectories_pending')
        if pending:
            _logger.warning(
                'Sandbox %s still holds %s undelivered trajectory journals',
                sandbox_id,
                pending,
            )
    except Exception:
        _logger.warning(
            'Could not unload conversations in sandbox %s; continuing',
            sandbox_id,
            exc_info=True,
        )
