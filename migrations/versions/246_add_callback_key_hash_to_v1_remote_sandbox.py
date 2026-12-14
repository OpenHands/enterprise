"""Add callback_key_hash to v1_remote_sandbox.

A sandbox presents a webhook key of its own (``X-Callback-Key``) on the webhook
endpoints, so the session key is not the credential a callback is checked
against. Only the hash of the key is stored. Existing rows stay NULL: those
sandboxes keep authenticating their webhooks with the session key.

Revision ID: 246
Revises: 245
Create Date: 2026-12-14
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '246'
down_revision: str | None = '245'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'v1_remote_sandbox',
        sa.Column('callback_key_hash', sa.String(), nullable=True),
    )
    op.create_index(
        op.f('ix_v1_remote_sandbox_callback_key_hash'),
        'v1_remote_sandbox',
        ['callback_key_hash'],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f('ix_v1_remote_sandbox_callback_key_hash'),
        table_name='v1_remote_sandbox',
    )
    op.drop_column('v1_remote_sandbox', 'callback_key_hash')
