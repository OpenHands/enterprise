"""Add tool_confirmation_decisions: who submitted an explicit tool decision.

One row per Enterprise submission of an explicit-confirmation decision. A row
is attributed to its submitter only when the agent server's decision record
echoes the row's id. See storage/tool_confirmation_decision.py.

Revision ID: 231
Revises: 230
Create Date: 2026-12-03
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '231'
down_revision: str | None = '230'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'tool_confirmation_decisions',
        sa.Column('id', sa.UUID(), primary_key=True),
        sa.Column(
            'org_id',
            sa.UUID(),
            sa.ForeignKey('org.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('conversation_id', sa.String(), nullable=False),
        sa.Column('request_id', sa.String(255), nullable=False),
        sa.Column('decision', sa.String(16), nullable=False),
        sa.Column('actor_type', sa.String(32), nullable=False),
        sa.Column('actor_user_id', sa.UUID(), nullable=True),
        sa.Column('credential', sa.String(32), nullable=False),
        sa.Column('api_key_id', sa.BigInteger(), nullable=True),
        sa.Column('status', sa.String(32), nullable=False, server_default='pending'),
        sa.Column('sdk_decision_id', sa.String(255), nullable=True),
        sa.Column('sdk_decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            'updated_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "decision IN ('accept', 'reject')",
            name='ck_tool_confirmation_decisions_decision',
        ),
    )
    op.create_index(
        'ix_tool_confirmation_decisions_request',
        'tool_confirmation_decisions',
        ['conversation_id', 'request_id'],
    )
    op.create_index(
        'ix_tool_confirmation_decisions_org_created',
        'tool_confirmation_decisions',
        ['org_id', 'created_at'],
    )
    op.create_index(
        'uq_tool_confirmation_decisions_one_attributed',
        'tool_confirmation_decisions',
        ['conversation_id', 'request_id'],
        unique=True,
        postgresql_where=sa.text("status = 'attributed'"),
    )


def downgrade() -> None:
    op.drop_table('tool_confirmation_decisions')
