"""Persist trajectory receipts and track unconfirmed pending sends."""

from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = '234'
down_revision = '233'

_OUTBOX = 'trajectory_ingress_outbox'
_RECEIPT_SCOPE = ['owner', 'conversation_id', 'reference', 'phase']


def _adopt_outbox(inspector: sa.Inspector) -> bool:
    if not inspector.has_table(_OUTBOX):
        return False
    columns = {column['name'] for column in inspector.get_columns(_OUTBOX)}
    unique = inspector.get_unique_constraints(_OUTBOX)
    if (
        columns
        != {
            *_RECEIPT_SCOPE,
            'sequence',
            'evidence',
            'published',
            'failures',
            'ready_at',
        }
        or inspector.get_pk_constraint(_OUTBOX)['constrained_columns'] != ['sequence']
        or not any(
            constraint['column_names'] == _RECEIPT_SCOPE for constraint in unique
        )
    ):
        raise RuntimeError('Unrecognized experimental trajectory outbox schema')
    import_module(
        'migrations.versions.231_replace_legacy_keycloak_type_with_git_provider_id'
    ).upgrade()
    return True


def _create_outbox() -> None:
    op.create_table(
        _OUTBOX,
        sa.Column('sequence', sa.Integer(), primary_key=True),
        sa.Column('owner', sa.String(), nullable=False),
        sa.Column('conversation_id', sa.Uuid(), nullable=False),
        sa.Column('reference', sa.Uuid(), nullable=False),
        sa.Column('phase', sa.String(), nullable=False),
        sa.Column('evidence', sa.JSON(), nullable=False),
        sa.Column('published', sa.Boolean(), nullable=False),
        sa.Column('failures', sa.Integer(), nullable=False),
        sa.Column(
            'ready_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(*_RECEIPT_SCOPE),
    )
    op.create_index(
        'ix_trajectory_ingress_outbox_unpublished',
        _OUTBOX,
        ['sequence'],
        postgresql_where=sa.text('NOT published'),
    )


def upgrade() -> None:
    adopted = False
    if not op.get_context().as_sql:
        inspector = sa.inspect(op.get_bind())
        adopted = _adopt_outbox(inspector)
        columns = inspector.get_columns('pending_messages')
        existing = next(
            (column for column in columns if column['name'] == 'delivery_status'),
            None,
        )
        if existing is not None:
            column_type = existing['type']
            if (
                not isinstance(column_type, sa.String)
                or column_type.length != 20
                or not existing['nullable']
            ):
                raise RuntimeError('Unrecognized experimental pending delivery schema')
            if not adopted:
                raise RuntimeError('Experimental pending delivery schema has no outbox')
            return
    if not adopted:
        _create_outbox()
    op.add_column(
        'pending_messages', sa.Column('delivery_status', sa.String(20), nullable=True)
    )
    # Legacy drains rewrote the task alias before making their first POST.
    op.execute(
        "UPDATE pending_messages SET delivery_status = 'unconfirmed' "
        "WHERE conversation_id NOT LIKE 'task-%'"
    )


def downgrade() -> None:
    op.drop_column('pending_messages', 'delivery_status')
    op.execute(f'LOCK TABLE {_OUTBOX} IN ACCESS EXCLUSIVE MODE')
    op.execute(
        f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM {_OUTBOX} WHERE NOT published) THEN
                RAISE EXCEPTION 'Cannot drop the trajectory outbox with unpublished receipts';
            ELSIF NOT EXISTS (SELECT 1 FROM {_OUTBOX}) THEN
                DROP TABLE {_OUTBOX};
            END IF;
        END $$
        """
    )
