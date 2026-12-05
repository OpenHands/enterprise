"""Add All Hands Mode: the org switch, the follow-up queue and the audit log.

All Hands Mode lets the members of an org send follow-up messages to the
conversations of an automation that runs as a service account. The org switch
is on for every org; nothing is sent until an automation turns the mode on.

Revision ID: 229
Revises: 228
Create Date: 2026-12-01
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '229'
down_revision: str | None = '228'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'org',
        sa.Column(
            'enable_all_hands_mode',
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )

    # ``conversation_id`` and ``user_id`` have no foreign key: the rows are a
    # record of who did what, and outlive a deleted conversation or user.
    op.create_table(
        'all_hands_message',
        sa.Column('id', sa.UUID(), primary_key=True),
        sa.Column('conversation_id', sa.String(), nullable=False),
        sa.Column('org_id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('content', sa.Text(), nullable=True),
        sa.Column('event_id', sa.String(), nullable=True),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['org_id'], ['org.id'], ondelete='CASCADE'),
    )
    op.create_index(
        'ix_all_hands_message_conversation',
        'all_hands_message',
        ['conversation_id', 'created_at', 'id'],
    )

    op.create_table(
        'conversation_audit_event',
        sa.Column('id', sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column('conversation_id', sa.String(), nullable=False),
        sa.Column('org_id', sa.UUID(), nullable=False),
        sa.Column('event_type', sa.String(32), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('user_email', sa.String(), nullable=True),
        sa.Column('message_id', sa.UUID(), nullable=True),
        sa.Column('event_id', sa.String(), nullable=True),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(['org_id'], ['org.id'], ondelete='CASCADE'),
    )
    op.create_index(
        'ix_conversation_audit_event_conversation',
        'conversation_audit_event',
        ['conversation_id', 'created_at', 'id'],
    )


def downgrade() -> None:
    op.drop_index(
        'ix_conversation_audit_event_conversation',
        table_name='conversation_audit_event',
    )
    op.drop_table('conversation_audit_event')
    op.drop_index('ix_all_hands_message_conversation', table_name='all_hands_message')
    op.drop_table('all_hands_message')
    op.drop_column('org', 'enable_all_hands_mode')
