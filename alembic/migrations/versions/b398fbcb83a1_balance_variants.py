"""Exact alternative differences, separate from the default reading of an interval."""
from alembic import op
import sqlalchemy as sa

revision = 'b398fbcb83a1'
down_revision = 'a67d92c5310b'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('balance_intervals', sa.Column('gap_options', sa.ARRAY(sa.Numeric(20, 4))))


def downgrade():
    op.drop_column('balance_intervals', 'gap_options')
