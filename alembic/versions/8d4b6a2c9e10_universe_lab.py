"""Persist isolated ETF universe comparisons and explicit approval evidence.

Revision ID: 8d4b6a2c9e10
Revises: 7c3f2a0b5e41
"""
from alembic import op
import sqlalchemy as sa

revision = "8d4b6a2c9e10"
down_revision = "7c3f2a0b5e41"
branch_labels = None
depends_on = None


def upgrade():
    # Unknown historical purposes and classification evidence remain NULL.
    op.add_column("experiment_runs", sa.Column("purpose", sa.String(40), nullable=True))
    op.add_column("universe_versions", sa.Column("origin_json", sa.JSON(), nullable=True))
    op.add_column("universe_versions", sa.Column("classification_evidence_json", sa.JSON(), nullable=True))
    op.create_table("simulation_universe_drafts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("baseline_config_json", sa.JSON(), nullable=False),
        sa.Column("candidate_tickers_json", sa.JSON(), nullable=False),
        sa.Column("declarations_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("promoted_version", sa.String(40), sa.ForeignKey("universe_versions.version")),
    )
    op.create_table("universe_comparisons",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("draft_id", sa.Integer(), sa.ForeignKey("simulation_universe_drafts.id"), nullable=False),
        sa.Column("draft_revision", sa.Integer(), nullable=False),
        sa.Column("draft_snapshot_json", sa.JSON(), nullable=False),
        sa.Column("settings_json", sa.JSON(), nullable=False),
        sa.Column("identity_json", sa.JSON(), nullable=False),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("scenarios_json", sa.JSON(), nullable=False),
        sa.Column("dataset_snapshot_id", sa.Integer(), sa.ForeignKey("dataset_snapshots.id")),
        sa.Column("metadata_json", sa.JSON()),
        sa.Column("status", sa.String(20), nullable=False, server_default="PENDING"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("execution_token", sa.String(40)),
        sa.Column("error", sa.String()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("started_at", sa.DateTime()),
        sa.Column("completed_at", sa.DateTime()),
    )
    op.create_index("ix_universe_comparisons_draft_id", "universe_comparisons", ["draft_id"])


def downgrade():
    connection = op.get_bind()
    for table in ("simulation_universe_drafts", "universe_comparisons"):
        if connection.scalar(sa.text(f"SELECT COUNT(*) FROM {table}")):
            raise RuntimeError("Cannot discard universe research evidence; restore a consistent backup or migrate forward.")
    if (connection.scalar(sa.text("SELECT COUNT(*) FROM experiment_runs WHERE purpose IS NOT NULL"))
            or connection.scalar(sa.text("SELECT COUNT(*) FROM universe_versions WHERE origin_json IS NOT NULL OR classification_evidence_json IS NOT NULL"))):
        raise RuntimeError("Cannot discard universe purpose or approval evidence; migrate forward.")
    op.drop_index("ix_universe_comparisons_draft_id", table_name="universe_comparisons")
    op.drop_table("universe_comparisons")
    op.drop_table("simulation_universe_drafts")
    op.drop_column("universe_versions", "classification_evidence_json")
    op.drop_column("universe_versions", "origin_json")
    op.drop_column("experiment_runs", "purpose")
