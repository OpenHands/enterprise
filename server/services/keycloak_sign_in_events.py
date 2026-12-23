"""Record the sign-ins that fail inside Keycloak in the audit log.

A sign-in that Keycloak refuses, such as a wrong password on its own sign-in
page, never comes back to this server, so no route can record it. Keycloak
saves each one as a ``LOGIN_ERROR`` event. A background loop reads the new
ones through the Admin REST API and records each as a refused sign-in
(``record_keycloak_sign_in_failure``).

A successful sign-in is not read here: the callback route records it when the
person comes back from Keycloak.

Every worker runs the loop. An audit event takes Keycloak's own event ID as
its ``event_id``, which is unique, so an event that several workers read, or
that one worker reads twice, is recorded once.

Nothing is read while Keycloak does not save events. An admin turns that on
and off in the realm's event settings.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.constants import KEYCLOAK_REALM_NAME, KEYCLOAK_SERVER_URL
from server.auth.keycloak_manager import get_keycloak_admin
from server.services.audit_service import (
    SOURCE_KEYCLOAK,
    record_keycloak_sign_in_failure,
)
from storage.audit_event_store import AuditEventStore

SYNC_INTERVAL_SECONDS = 60
# How far back a read goes when no Keycloak event is recorded yet, or none
# since. The realm template keeps saved events this long.
LOOKBACK = timedelta(days=7)
# Keycloak stamps an event before it stores it, so a read starts a little
# before the newest event that is already recorded.
OVERLAP = timedelta(minutes=1)
PAGE_SIZE = 100

_task: asyncio.Task[None] | None = None


async def sync_keycloak_sign_in_failures() -> None:
    """Record the failed sign-ins Keycloak saved since the last one recorded."""
    floor = datetime.now(UTC) - LOOKBACK
    latest = await AuditEventStore.latest_occurred_at(SOURCE_KEYCLOAK, floor)
    since = latest - OVERLAP if latest else floor
    # The first call in a process connects to Keycloak with a blocking request.
    keycloak_admin = await asyncio.to_thread(get_keycloak_admin)
    events: list[dict[str, Any]] = []
    while True:
        page = await keycloak_admin.a_get_events(
            {
                'type': 'LOGIN_ERROR',
                'dateFrom': int(since.timestamp() * 1000),
                'first': len(events),
                'max': PAGE_SIZE,
            }
        )
        events.extend(page)
        if len(page) < PAGE_SIZE:
            break
    # Oldest first: the next read then carries on from where a failed one stopped.
    for event in sorted(events, key=lambda event: event['time']):
        details = event.get('details') or {}
        await record_keycloak_sign_in_failure(
            event_id=UUID(event['id']),
            occurred_at=datetime.fromtimestamp(event['time'] / 1000, UTC),
            provider=details.get('identity_provider') or 'keycloak',
            reason=event.get('error'),
            user_id=event.get('userId'),
            username=details.get('username'),
            ip=event.get('ipAddress'),
        )


def start_keycloak_sign_in_event_sync() -> None:
    """Start reading in the background. Does nothing on an install without Keycloak."""
    global _task
    if _task is not None or not (KEYCLOAK_SERVER_URL and KEYCLOAK_REALM_NAME):
        return
    _task = asyncio.create_task(_run(), name='keycloak-sign-in-events')


async def stop_keycloak_sign_in_event_sync() -> None:
    global _task
    task, _task = _task, None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def _run() -> None:
    while True:
        try:
            await sync_keycloak_sign_in_failures()
        except Exception as e:
            # Keycloak being unreachable is the usual cause. The next read
            # starts from the same place, so nothing is skipped.
            logger.warning(
                'keycloak_sign_in_event_sync_failed',
                extra={'error': f'{type(e).__name__}: {e}'},
            )
        await asyncio.sleep(SYNC_INTERVAL_SECONDS)
