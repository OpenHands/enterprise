"""Add v1_remote_sandbox.managed_confirmation_key_id.

The attestation key id a K8s agent sandbox's agent server was last initialized
to trust in managed tool-confirmation mode. NULL for unmanaged sandboxes and
for every existing row, so sandboxes launched before the opt-in keep their
legacy confirmation policy. See
openhands/app_server/sandbox/managed_confirmation.py.

Revision ID: 233
Revises: 232
Create Date: 2026-12-03
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '233'
down_revision: str | None = '232'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'v1_remote_sandbox',
        sa.Column('managed_confirmation_key_id', sa.String(length=128), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('v1_remote_sandbox', 'managed_confirmation_key_id')
