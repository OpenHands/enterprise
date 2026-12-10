"""Idempotency-Key records for the send-message route, kept in Redis."""

import hashlib
import json
import logging
from enum import Enum
from typing import Any
from uuid import UUID

from openhands.app_server.utils.redis import get_redis_client_async, redis_exceptions

_logger = logging.getLogger(__name__)

# Longer than the agent-server forward timeout, so a key held by a crashed
# request frees itself.
IN_FLIGHT_TTL_SECONDS = 120
OUTCOME_TTL_SECONDS = 24 * 60 * 60


class Delivery(str, Enum):
    IN_FLIGHT = 'in_flight'
    SAVED = 'saved'
    UNKNOWN = 'unknown'


class IdempotencyUnavailable(Exception):
    """Raised when Redis cannot be used to check an Idempotency-Key."""


def request_fingerprint(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _redis_key(conversation_id: UUID, idempotency_key: str) -> str:
    digest = hashlib.sha256(idempotency_key.encode()).hexdigest()
    return f'send_message_idempotency:{conversation_id.hex}:{digest}'


async def claim_idempotency_key(
    conversation_id: UUID, idempotency_key: str, fingerprint: str
) -> tuple[Delivery, str] | None:
    """Claim the key; return the earlier (delivery, fingerprint) if already used."""
    redis = get_redis_client_async()
    key = _redis_key(conversation_id, idempotency_key)
    claimed = json.dumps({'delivery': Delivery.IN_FLIGHT.value, 'fp': fingerprint})
    try:
        for _ in range(3):
            if await redis.set(key, claimed, nx=True, ex=IN_FLIGHT_TTL_SECONDS):
                return None
            raw = await redis.get(key)
            if raw is not None:
                record = json.loads(raw)
                return Delivery(record['delivery']), record['fp']
    except redis_exceptions.RedisError as e:
        raise IdempotencyUnavailable from e
    raise IdempotencyUnavailable('Idempotency-Key record kept expiring')


async def record_delivery(
    conversation_id: UUID,
    idempotency_key: str,
    fingerprint: str,
    delivery: Delivery | None,
) -> None:
    """Store the outcome for the key, or release it when nothing was saved."""
    redis = get_redis_client_async()
    key = _redis_key(conversation_id, idempotency_key)
    try:
        if delivery is None:
            await redis.delete(key)
        else:
            value = json.dumps({'delivery': delivery.value, 'fp': fingerprint})
            await redis.set(key, value, ex=OUTCOME_TTL_SECONDS)
    except redis_exceptions.RedisError:
        _logger.warning(
            'send_message:idempotency_record_failed',
            extra={'conversation_id': str(conversation_id)},
        )
