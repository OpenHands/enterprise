"""Delete the audit events that are older than the retention.

An audit event keeps the actor's email and IP address after that user is
deleted, so the retention is what bounds how long they are held. A Super Admin
sets it; this task deletes the older events. Nothing else can delete from
``audit_event`` (see ``AuditEventStore.purge_before``).

The same retention bounds the audit log of a service account's conversation
(``conversation_audit_event``, All Hands Mode), which keeps the user's id and
email the same way.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from server.logger import logger
from storage.all_hands import (
    ConversationAuditEvent,
    purge_conversation_audit_events_before,
)
from storage.audit_event import AuditEvent
from storage.audit_event_store import AuditEventStore
from storage.database import session_maker
from storage.instance_settings_store import InstanceSettingsStore
from storage.maintenance_task import (
    MaintenanceTask,
    MaintenanceTaskProcessor,
    MaintenanceTaskStatus,
)


class AuditEventRetentionProcessor(MaintenanceTaskProcessor):
    async def __call__(self, task: MaintenanceTask) -> dict:
        del task
        retention_days = await InstanceSettingsStore.get_audit_log_retention_days()
        cutoff = datetime.now(UTC) - timedelta(days=retention_days)
        purged = await AuditEventStore.purge_before(cutoff)
        conversation_events_purged = await purge_conversation_audit_events_before(
            cutoff
        )
        result = {
            'retention_days': retention_days,
            'purged': purged,
            'conversation_events_purged': conversation_events_purged,
        }
        logger.info('audit_event_retention_purge_done', extra=result)
        return result


def enqueue_audit_event_retention_task() -> bool:
    """Queue one purge task when audit events of either log exist and none is
    already queued."""
    processor_type = (
        f'{AuditEventRetentionProcessor.__module__}.'
        f'{AuditEventRetentionProcessor.__name__}'
    )
    with session_maker() as session:
        if (
            session.query(AuditEvent.id).limit(1).first() is None
            and session.query(ConversationAuditEvent.id).limit(1).first() is None
        ):
            return False
        queued = (
            session.query(MaintenanceTask)
            .filter(
                MaintenanceTask.status.in_(
                    [MaintenanceTaskStatus.PENDING, MaintenanceTaskStatus.WORKING]
                ),
                MaintenanceTask.processor_type == processor_type,
            )
            .count()
        )
        if queued:
            return False
        task = MaintenanceTask(status=MaintenanceTaskStatus.PENDING, delay=0)
        task.set_processor(AuditEventRetentionProcessor())
        session.add(task)
        session.commit()
        return True
