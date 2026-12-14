"""Owner-approved starting balance, undo history and deduplication of card questions."""
from alembic import op
import sqlalchemy as sa


revision = 'a67d92c5310b'
down_revision = 'f82a93c5b170'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('sync_state', sa.Column('card_notice', sa.String(64)))
    op.add_column('sync_state', sa.Column('card_snoozed_until', sa.TIMESTAMP()))
    op.create_table(
        'card_openings',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.BigInteger(), sa.ForeignKey('user.id'), nullable=False),
        sa.Column('source', sa.String(16), nullable=False),
        sa.Column('snapshot_id', sa.Integer(), sa.ForeignKey('balance_snapshots.id'), nullable=False),
        sa.Column('previous_estimate', sa.Numeric(20, 4), nullable=False),
        sa.Column('confirmed_at', sa.TIMESTAMP(), nullable=False),
        sa.Column('revoked_at', sa.TIMESTAMP()),
    )
    op.create_index('ix_card_openings_owner', 'card_openings', ['user_id', 'source', 'id'])


def downgrade():
    op.drop_index('ix_card_openings_owner', table_name='card_openings')
    op.drop_table('card_openings')
    op.drop_column('sync_state', 'card_snoozed_until')
    op.drop_column('sync_state', 'card_notice')
