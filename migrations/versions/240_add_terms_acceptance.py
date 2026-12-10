"""Record prospective acceptance of versioned legal documents."""

import sqlalchemy as sa
from alembic import op

revision: str = '240'
down_revision: str = '239'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'terms_acceptance',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column(
            'user_id',
            sa.Uuid(),
            sa.ForeignKey('user.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('document_version', sa.String(), nullable=False),
        sa.Column('accepted_at', sa.DateTime(), nullable=False),
    )
    op.create_index('ix_terms_acceptance_user_id', 'terms_acceptance', ['user_id'])


def downgrade() -> None:
    op.drop_table('terms_acceptance')
