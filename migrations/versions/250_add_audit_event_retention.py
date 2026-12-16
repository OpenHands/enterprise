"""Add audit log retention: the setting, the delete guard and the purge's index.

``instance_settings.audit_log_retention_days`` is how many days a Super Admin
keeps audit events; NULL is the default. A trigger rejects every DELETE on
``audit_event`` unless its transaction has set ``audit_event.retention_purge``,
which only the retention job does (``AuditEventStore.purge_before``). That job
finds the events past the retention through the index on ``occurred_at``.

Revision ID: 250
Revises: 249
Create Date: 2026-12-12
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '250'
down_revision: str | None = '249'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'instance_settings',
        sa.Column('audit_log_retention_days', sa.Integer(), nullable=True),
    )
    op.create_index('ix_audit_event_occurred_at', 'audit_event', ['occurred_at'])
    op.execute(
        """
        CREATE FUNCTION audit_event_reject_delete() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF current_setting('audit_event.retention_purge', true)
                IS DISTINCT FROM 'on' THEN
                RAISE EXCEPTION
                    'audit_event rows are deleted only by the retention job';
            END IF;
            RETURN NULL;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_event_reject_delete
        BEFORE DELETE ON audit_event
        FOR EACH STATEMENT EXECUTE FUNCTION audit_event_reject_delete()
        """
    )


def downgrade() -> None:
    op.execute('DROP TRIGGER audit_event_reject_delete ON audit_event')
    op.execute('DROP FUNCTION audit_event_reject_delete()')
    op.drop_index('ix_audit_event_occurred_at', table_name='audit_event')
    op.drop_column('instance_settings', 'audit_log_retention_days')
