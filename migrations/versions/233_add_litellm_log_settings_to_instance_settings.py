"""Add LiteLLM proxy logging controls to instance_settings.

Super Admins can persist desired ``set_verbose``, ``disable_error_logs`` and
``log_level`` values for the bundled LiteLLM proxy. The deployment packaging
templates these into the proxy's ``config.yaml``/env; the proxy picks them up
on next restart. No runtime mutation of the proxy config.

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


def upgrade() -> None:
    op.add_column(
        'instance_settings',
        sa.Column('litellm_log_settings', sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('instance_settings', 'litellm_log_settings')
