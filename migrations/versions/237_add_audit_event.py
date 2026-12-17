"""Add audit_event: who changed what, when and from where.

One row per audited change. Rows are append-only: a trigger rejects every
UPDATE. The table has no foreign keys, so deleting a user or an organization
never touches it; names and emails are copied into the row instead.

Revision ID: 237
Revises: 236
Create Date: 2026-12-04
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '237'
down_revision: str | None = '236'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'audit_event',
        sa.Column('id', sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column('event_id', sa.UUID(), nullable=False),
        sa.Column(
            'occurred_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('action', sa.String(64), nullable=False),
        sa.Column('category', sa.String(32), nullable=False),
        sa.Column('outcome', sa.String(16), nullable=False),
        sa.Column('org_id', sa.UUID(), nullable=True),
        sa.Column('org_name', sa.String(), nullable=True),
        sa.Column('actor_type', sa.String(32), nullable=False),
        sa.Column('actor_user_id', sa.UUID(), nullable=True),
        sa.Column('actor_email', sa.String(), nullable=True),
        sa.Column('actor_role', sa.String(32), nullable=True),
        sa.Column('auth_method', sa.String(32), nullable=True),
        sa.Column('target_type', sa.String(64), nullable=True),
        sa.Column('target_id', sa.String(), nullable=True),
        sa.Column('target_name', sa.String(), nullable=True),
        sa.Column(
            'changes',
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            'metadata',
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column('ip', sa.String(), nullable=True),
        sa.Column('user_agent', sa.Text(), nullable=True),
        sa.Column('source', sa.String(32), nullable=False),
        sa.UniqueConstraint('event_id', name='uq_audit_event_event_id'),
    )
    op.create_index('ix_audit_event_org_id_id', 'audit_event', ['org_id', 'id'])
    op.execute(
        """
        CREATE FUNCTION audit_event_reject_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'audit_event rows are append-only';
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_event_reject_update
        BEFORE UPDATE ON audit_event
        FOR EACH ROW EXECUTE FUNCTION audit_event_reject_update()
        """
    )


def downgrade() -> None:
    op.drop_index('ix_audit_event_org_id_id', table_name='audit_event')
    # Dropping the table drops its trigger; the function is a separate object.
    op.drop_table('audit_event')
    op.execute('DROP FUNCTION audit_event_reject_update()')
