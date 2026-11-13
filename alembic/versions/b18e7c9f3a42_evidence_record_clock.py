"""Bind actual evidence receipt time; older unsealed records stay unknown."""
from alembic import op
import sqlalchemy as sa

revision = 'b18e7c9f3a42'
down_revision = 'af6d8c4e2b31'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('economic_evidence', sa.Column('record_hash', sa.String(64)))


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT COUNT(*) FROM economic_evidence WHERE record_hash IS NOT NULL')):
        raise RuntimeError('Recorded evidence exists; restore a consistent backup or repair forward.')
    op.drop_column('economic_evidence', 'record_hash')
