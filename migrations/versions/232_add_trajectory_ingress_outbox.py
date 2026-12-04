"""Persist Cloud trajectory receipts while the archive is unavailable."""

from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = '232'
down_revision = '231'

_OUTBOX = 'trajectory_ingress_outbox'
_RECEIPT_SCOPE = ['owner', 'conversation_id', 'reference', 'phase']


def adopt_experimental_outbox() -> bool:
    """Reconcile the Keycloak rewrite for an already-installed pilot outbox."""
    inspector = sa.inspect(op.get_bind())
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


def upgrade() -> None:
    if not op.get_context().as_sql and adopt_experimental_outbox():
        return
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


def downgrade() -> None:
    op.execute(f'LOCK TABLE {_OUTBOX} IN ACCESS EXCLUSIVE MODE')
    op.execute(
        f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM {_OUTBOX} WHERE NOT published) THEN
                RAISE EXCEPTION 'Cannot drop the trajectory outbox with unpublished receipts';
            END IF;
        END $$
        """
    )
    op.drop_table(_OUTBOX)
