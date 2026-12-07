"""Let a stalled Slack thread start be recovered safely.

Revision 233 claims a Slack thread with a ``pending`` row while its
conversation starts. A start whose worker was cancelled or killed left that
row pending for good, so the thread kept answering "still starting".

Two nullable columns, written only by the start that holds a pending row:

- ``heartbeat_at``: refreshed while the start is alive.
- ``create_started_at``: set by a compare-and-set on the holder's own pending
  row immediately before the start asks the agent server to create the
  conversation. The start does not ask until this succeeds.

A pending row without ``create_started_at`` therefore has no conversation and
can be released once its holder is gone; releasing it also fences that holder,
whose compare-and-set then fails. A row with ``create_started_at`` may have a
conversation and is never released automatically.

Rows written before this revision have neither column set and keep the
revision 233 behavior. Code older than this revision does not read or write
the columns, so they are safe during a rolling deployment.

Revision ID: 234
Revises: 233
Create Date: 2026-12-07
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '234'
down_revision: str | None = '233'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'slack_conversation',
        sa.Column('heartbeat_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        'slack_conversation',
        sa.Column('create_started_at', sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('slack_conversation', 'create_started_at')
    op.drop_column('slack_conversation', 'heartbeat_at')
