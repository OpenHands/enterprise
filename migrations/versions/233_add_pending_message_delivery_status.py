"""Track pending message sends with an unconfirmed outcome."""

from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = '233'
down_revision = '232'


def upgrade() -> None:
    if not op.get_context().as_sql:
        columns = sa.inspect(op.get_bind()).get_columns('pending_messages')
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
            migration = import_module(
                'migrations.versions.232_add_trajectory_ingress_outbox'
            )
            if not migration.adopt_experimental_outbox():
                raise RuntimeError('Experimental pending delivery schema has no outbox')
            return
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
