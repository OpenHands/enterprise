"""The record of what happened in Cyber, for the organization's audit log.

The security tests and findings themselves are rows of their own; this adds
who did what, and when. A record never carries a finding's text or evidence.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from uuid import UUID, uuid4

from server.services.audit_service import CATEGORY_CYBER, record_service_audit_event

logger = logging.getLogger(__name__)


async def record_cyber_event(
    *,
    org_id: UUID,
    user_id: UUID | None,
    action: str,
    target_type: str,
    target_id: str,
    target_name: str | None,
) -> None:
    """Record an event that happens outside a web request. Never raises."""
    try:
        await record_service_audit_event(
            source='cyber',
            event_id=uuid4(),
            occurred_at=datetime.now(timezone.utc),
            org_id=org_id,
            action=action,
            category=CATEGORY_CYBER,
            actor_user_id=user_id,
            actor_type=None if user_id else 'system',
            target_type=target_type,
            target_id=target_id,
            target_name=target_name,
            changes=[],
        )
    except Exception:
        logger.exception('cyber:audit_record_failed', extra={'action': action})
