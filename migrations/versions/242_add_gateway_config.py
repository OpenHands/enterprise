"""Add ``gateway_config``: per-org LLM gateway configuration with a driver kind.

Each ``customer_gateway_org_config`` row is copied with ``kind = 'openai_compatible'``
and its profile JSON, encrypted, as ``config``. ``gateway_id`` is kept because
outstanding inference tokens carry it, and ``enabled_since`` is kept because the
relay refuses sandboxes created before it.

The store reads ``gateway_config``. It still writes ``customer_gateway_org_config`` as
well, so a rollback to code that reads only the old table finds current settings. The
migration is non-destructive: ``customer_gateway_org_config`` is not dropped, and the
downgrade keeps both tables. A re-upgrade after a rollback copies the old table again
over existing org rows, because the old code wrote only there.

Revision ID: 242
Revises: 241
Create Date: 2026-12-07
"""

import json
from typing import Any, Sequence
from uuid import uuid4

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import insert

revision: str = '242'
down_revision: str | None = '241'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = 'gateway_config'
_LEGACY = 'customer_gateway_org_config'
KIND = 'openai_compatible'

_legacy = sa.table(
    _LEGACY,
    sa.column('org_id', sa.Uuid()),
    sa.column('gateway_id', sa.String()),
    sa.column('enabled', sa.Boolean()),
    sa.column('profile', sa.JSON()),
    sa.column('updated_by', sa.String()),
    sa.column('updated_at', sa.DateTime(timezone=True)),
    sa.column('enabled_since', sa.DateTime(timezone=True)),
)
_target = sa.table(
    _TABLE,
    sa.column('id', sa.Uuid()),
    sa.column('org_id', sa.Uuid()),
    sa.column('kind', sa.String()),
    sa.column('gateway_id', sa.String()),
    sa.column('config', sa.String()),
    sa.column('enabled', sa.Boolean()),
    sa.column('enabled_since', sa.DateTime(timezone=True)),
    sa.column('updated_by', sa.String()),
    sa.column('updated_at', sa.DateTime(timezone=True)),
)


def _encrypt_json(value: dict[str, Any]) -> str:
    from storage.encrypt_utils import encrypt_value

    return encrypt_value(json.dumps(value))


def copy_legacy_rows(bind: sa.Connection) -> int:
    rows = bind.execute(sa.select(_legacy)).mappings().all()
    for row in rows:
        values = {
            'kind': KIND,
            'gateway_id': row['gateway_id'],
            'config': _encrypt_json(row['profile']),
            'enabled': row['enabled'],
            'enabled_since': row['enabled_since'],
            'updated_by': row['updated_by'],
            'updated_at': row['updated_at'],
        }
        stmt = insert(_target).values(id=uuid4(), org_id=row['org_id'], **values)
        bind.execute(stmt.on_conflict_do_update(index_elements=['org_id'], set_=values))
    return len(rows)


def upgrade() -> None:
    bind = op.get_bind()
    tables = sa.inspect(bind).get_table_names()
    if 'legal_document_acceptance' not in tables:
        raise RuntimeError(
            'Revision 241 is stamped but legal_document_acceptance is missing. '
            'Run `alembic stamp 240` and then `alembic upgrade head`.'
        )
    if _TABLE not in tables:
        op.create_table(
            _TABLE,
            sa.Column('id', sa.Uuid(), primary_key=True),
            sa.Column(
                'org_id',
                sa.Uuid(),
                sa.ForeignKey('org.id', ondelete='CASCADE'),
                nullable=True,
            ),
            sa.Column('kind', sa.String(), nullable=False),
            sa.Column('gateway_id', sa.String(), nullable=False),
            sa.Column('config', sa.String(), nullable=False),
            sa.Column(
                'enabled', sa.Boolean(), nullable=False, server_default=sa.false()
            ),
            sa.Column('enabled_since', sa.DateTime(timezone=True), nullable=True),
            sa.Column('updated_by', sa.String(), nullable=False),
            sa.Column(
                'updated_at',
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.UniqueConstraint('org_id', name='uq_gateway_config_org_id'),
        )
        op.create_index(
            'uq_gateway_config_deployment_default',
            _TABLE,
            [sa.text('(org_id IS NULL)')],
            unique=True,
            postgresql_where=sa.text('org_id IS NULL'),
        )
    copy_legacy_rows(bind)


def downgrade() -> None:
    # Non-destructive: rollback keeps gateway_config (and the deployment default row,
    # which has no legacy counterpart). Older code reads customer_gateway_org_config.
    pass
