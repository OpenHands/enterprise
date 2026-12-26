"""Add the sandbox specs for OpenSandbox and the templates built from them.

Revision ID: 255
Revises: 254
Create Date: 2026-12-24
"""

from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '255'
down_revision: str | None = '254'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'opensandbox_spec',
        sa.Column('name', sa.String(), primary_key=True),
        sa.Column('image', sa.String(), nullable=True),
        sa.Column('working_dir', sa.String(), nullable=False),
        sa.Column('environment', sa.JSON(), nullable=False),
        sa.Column('cpu', sa.String(), nullable=False),
        sa.Column('memory', sa.String(), nullable=False),
        sa.Column('disk', sa.String(), nullable=False),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            'updated_at',
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_table(
        'opensandbox_template',
        sa.Column('id', sa.String(), primary_key=True),
        sa.Column('spec_name', sa.String(), nullable=False),
        sa.Column('fingerprint', sa.String(), nullable=False),
        sa.Column('state', sa.String(), nullable=False),
        sa.Column('error', sa.String(), nullable=True),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            'state_changed_at',
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "state IN ('building', 'ready', 'failed')",
            name='ck_opensandbox_template_state',
        ),
    )
    op.create_index(
        'ix_opensandbox_template_spec_name', 'opensandbox_template', ['spec_name']
    )


def downgrade() -> None:
    op.drop_table('opensandbox_template')
    op.drop_table('opensandbox_spec')
