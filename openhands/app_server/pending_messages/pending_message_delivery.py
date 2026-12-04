import logging

import httpx

from openhands.app_server.pending_messages.pending_message_models import PendingMessage
from openhands.app_server.pending_messages.pending_message_service import (
    PendingMessageService,
)

logger = logging.getLogger(__name__)

_BEFORE_SEND_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


async def deliver_pending_message(
    pending: PendingMessageService,
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    message: PendingMessage,
    *,
    owner_retry: bool = False,
) -> None:
    conversation_id = message.conversation_id
    if not await pending.claim_message_delivery(
        conversation_id, message.id, owner_retry=owner_retry
    ):
        return

    body = {
        'role': message.role,
        'content': [item.model_dump(mode='json') for item in message.content],
        'run': True,
    }
    try:
        try:
            response = await client.post(
                url, json=body, headers=headers, timeout=30.0, follow_redirects=False
            )
        except _BEFORE_SEND_ERRORS:
            response = await client.post(
                url, json=body, headers=headers, timeout=30.0, follow_redirects=False
            )
        response.raise_for_status()
    except _BEFORE_SEND_ERRORS:
        await pending.allow_message_retry(conversation_id, message.id)
        logger.warning(
            'Queued message %s for conversation %s could not connect and can be retried',
            message.id,
            conversation_id,
            exc_info=True,
        )
    except httpx.HTTPError:
        logger.warning(
            'Queued message %s for conversation %s needs delivery reconciliation',
            message.id,
            conversation_id,
            exc_info=True,
        )
    else:
        await pending.delete_message(conversation_id, message.id)
