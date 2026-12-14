"""Personal payday settings, masked payment references and reconciliation inputs."""
from alembic import op
import sqlalchemy as sa

revision = 'f82a93c5b170'
down_revision = 'e7a3c9d15b42'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('sync_state', sa.Column('loading_month', sa.Date()))
    op.add_column('user', sa.Column('payday', sa.SmallInteger()))
    op.add_column('user', sa.Column('payday_card', sa.String(4)))
    op.add_column('user', sa.Column('payday_digest', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('user', sa.Column('payday_sent_on', sa.Date()))
    op.add_column('accounting', sa.Column('card_last4', sa.String(4)))
    op.add_column('accounting', sa.Column('payday_for', sa.Date()))
    op.create_unique_constraint('uq_accounting_owner_payday', 'accounting', ['user_id', 'payday_for'])
    op.add_column('balance_intervals', sa.Column('payment_digest', sa.String(64)))
    op.create_index('ix_accounting_owner_time', 'accounting', ['user_id', 'created_at'])
    op.create_index('ix_source_owner_time', 'source_transactions', ['user_id', 'source', 'occurred_at'])


def downgrade():
    op.drop_column('sync_state', 'loading_month')
    op.drop_index('ix_source_owner_time', table_name='source_transactions')
    op.drop_index('ix_accounting_owner_time', table_name='accounting')
    op.drop_column('balance_intervals', 'payment_digest')
    op.drop_constraint('uq_accounting_owner_payday', 'accounting', type_='unique')
    op.drop_column('accounting', 'payday_for')
    op.drop_column('accounting', 'card_last4')
    op.drop_column('user', 'payday_sent_on')
    op.drop_column('user', 'payday_digest')
    op.drop_column('user', 'payday_card')
    op.drop_column('user', 'payday')
