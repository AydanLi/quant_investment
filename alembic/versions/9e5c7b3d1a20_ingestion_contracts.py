"""Preserve rejected inputs and bind new snapshots to their input contracts."""
from alembic import op
import sqlalchemy as sa

revision = "9e5c7b3d1a20"
down_revision = "8d4b6a2c9e10"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("data_ingestion_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("attempt_key", sa.String(80), nullable=False, unique=True),
        sa.Column("recorded_at", sa.DateTime(), nullable=False),
        sa.Column("requested_config_json", sa.JSON(), nullable=False),
        sa.Column("input_contract_hash", sa.String(64), nullable=False),
        sa.Column("outcome", sa.String(30), nullable=False),
        sa.Column("payload_encoding", sa.String(30), nullable=False),
        sa.Column("payload_blob", sa.LargeBinary(), nullable=False),
        sa.Column("payload_sha256", sa.String(64), nullable=False),
        sa.Column("diagnostic_json", sa.JSON(), nullable=False),
        sa.Column("record_hash", sa.String(64), nullable=False))
    with op.batch_alter_table("dataset_snapshots") as batch:
        batch.add_column(sa.Column("input_contract_json", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("input_contract_hash", sa.String(64), nullable=True))
        batch.add_column(sa.Column("ingestion_attempt_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_dataset_snapshots_ingestion_attempt_id_data_ingestion_attempts",
            "data_ingestion_attempts", ["ingestion_attempt_id"], ["id"])


def downgrade():
    connection = op.get_bind()
    if (connection.scalar(sa.text("SELECT COUNT(*) FROM data_ingestion_attempts"))
        or connection.scalar(sa.text("SELECT COUNT(*) FROM dataset_snapshots WHERE input_contract_json IS NOT NULL OR input_contract_hash IS NOT NULL OR ingestion_attempt_id IS NOT NULL"))):
        raise RuntimeError("Cannot discard ingestion evidence; restore a consistent backup or migrate forward.")
    with op.batch_alter_table("dataset_snapshots") as batch:
        batch.drop_constraint("fk_dataset_snapshots_ingestion_attempt_id_data_ingestion_attempts", type_="foreignkey")
        batch.drop_column("ingestion_attempt_id")
        batch.drop_column("input_contract_hash")
        batch.drop_column("input_contract_json")
    op.drop_table("data_ingestion_attempts")
