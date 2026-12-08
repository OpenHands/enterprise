"""Let one Slack thread map to only one conversation.

A Slack thread is identified by ``(channel_id, parent_id)``. Until now nothing
stopped two starts for the same thread (for example a reply's repository
picker and the parent's picker) from each saving a row, after which every
mention in the thread failed.

``status`` records a row's lifecycle: ``pending`` while its conversation is
starting, ``active`` once it has started. ``start_task_id`` names the start
task of a ``pending`` row, so another worker can tell from the start task
whether that start finished.

Two more nullable columns are written only by the start that holds a pending
row, so a start whose worker was cancelled or killed cannot leave its thread
"still starting" for good:

- ``heartbeat_at``: refreshed while the start is alive.
- ``create_started_at``: set by a compare-and-set on the holder's own pending
  row immediately before the start asks the agent server to create the
  conversation. The start does not ask until this succeeds.

A pending row without ``create_started_at`` has no conversation and can be
released once its holder is gone; releasing it also fences that holder, whose
compare-and-set then fails.

Upgrade, in order:

1. Add ``status`` (nullable), ``start_task_id``, ``heartbeat_at`` and
   ``create_started_at``.
2. Mark ``active`` every row that is the only row of its thread
   (``parent_id`` not NULL). Threads that already have several rows keep a
   NULL status on every row: nothing picks among them and nothing is deleted;
   the application refuses to route those threads.
3. Give ``status`` the server default ``active``, so rows that code older than
   this revision inserts without a status during a rolling deployment are
   active and covered by the index below.
4. Add a unique index on ``(channel_id, parent_id)`` over rows with a status.

An old writer that inserts a second row for a thread that already has one now
fails with a unique violation instead of adding a duplicate. That old code
inserts after it has started its conversation, so such a start is left running
without a Slack mapping; it stops once no old code is serving Slack.

slack_conversation is small, so plain transactional statements are used (see
revision 117 for why CREATE INDEX CONCURRENTLY is not available here).

Revision ID: 233
Revises: 232
Create Date: 2026-12-07
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '233'
down_revision: str | None = '232'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = 'uq_slack_conversation_thread'


def upgrade() -> None:
    op.add_column('slack_conversation', sa.Column('status', sa.String(), nullable=True))
    op.add_column(
        'slack_conversation', sa.Column('start_task_id', sa.Uuid(), nullable=True)
    )
    op.add_column(
        'slack_conversation',
        sa.Column('heartbeat_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        'slack_conversation',
        sa.Column('create_started_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        sa.text(
            """
            UPDATE slack_conversation AS sc
            SET status = 'active'
            WHERE sc.parent_id IS NOT NULL
              AND NOT EXISTS (
                SELECT 1
                FROM slack_conversation AS other
                WHERE other.channel_id = sc.channel_id
                  AND other.parent_id = sc.parent_id
                  AND other.id <> sc.id
              )
            """
        )
    )
    op.alter_column('slack_conversation', 'status', server_default=sa.text("'active'"))
    op.create_index(
        INDEX_NAME,
        'slack_conversation',
        ['channel_id', 'parent_id'],
        unique=True,
        postgresql_where=sa.text('status IS NOT NULL'),
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name='slack_conversation')
    op.drop_column('slack_conversation', 'create_started_at')
    op.drop_column('slack_conversation', 'heartbeat_at')
    op.drop_column('slack_conversation', 'start_task_id')
    op.drop_column('slack_conversation', 'status')
