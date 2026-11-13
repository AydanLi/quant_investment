"""Immutable economic evidence and snapshot view bindings; raw facts unchanged."""
from alembic import op
import sqlalchemy as sa

revision = 'af6d8c4e2b31'
down_revision = '9e5c7b3d1a20'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('economic_evidence',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('kind', sa.String(40), nullable=False),
        sa.Column('event_id', sa.String(160), nullable=False),
        sa.Column('revision_hash', sa.String(64), nullable=False, unique=True),
        sa.Column('terms_json', sa.JSON(), nullable=False),
        sa.Column('documents_json', sa.JSON(), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('published_at', sa.DateTime()),
        sa.Column('recorded_at', sa.DateTime(), nullable=False),
        sa.Column('recorded_by', sa.String(120), nullable=False),
        sa.Column('supersedes_id', sa.Integer(), sa.ForeignKey('economic_evidence.id'), unique=True))
    op.add_column('dataset_snapshots', sa.Column('economic_evidence_json', sa.JSON()))
    op.add_column('dataset_snapshots', sa.Column('economic_evidence_hash', sa.String(64)))


def downgrade():
    connection = op.get_bind()
    if (connection.scalar(sa.text('SELECT COUNT(*) FROM economic_evidence')) or
        connection.scalar(sa.text('SELECT COUNT(*) FROM dataset_snapshots WHERE economic_evidence_json IS NOT NULL'))):
        raise RuntimeError('Economic evidence exists; use a consistent backup or a forward repair.')
    op.drop_column('dataset_snapshots', 'economic_evidence_hash')
    op.drop_column('dataset_snapshots', 'economic_evidence_json')
    op.drop_table('economic_evidence')
