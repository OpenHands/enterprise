"""Record which Agent Profile started a sandbox, and a start task's fallback.

``v1_remote_sandbox.agent_profile_id`` is the profile a sandbox was started
with. A launch that shares sandboxes joins only one started with the same
profile. Existing rows stay NULL: they are joined only by a launch that
resolved no profile.

``app_conversation_start_task.sandbox_reuse_fallback`` says whether a launch
that asked to share a sandbox had to start a new one. Existing rows stay NULL:
they did not ask.

Revision ID: 238
Revises: 237
Create Date: 2026-12-09
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '238'
down_revision: str | None = '237'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'v1_remote_sandbox',
        sa.Column('agent_profile_id', sa.String(), nullable=True),
    )
    op.add_column(
        'app_conversation_start_task',
        sa.Column('sandbox_reuse_fallback', sa.Boolean(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('app_conversation_start_task', 'sandbox_reuse_fallback')
    op.drop_column('v1_remote_sandbox', 'agent_profile_id')
