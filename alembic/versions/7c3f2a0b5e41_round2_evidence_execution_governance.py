"""round2_evidence_execution_governance

Revision ID: 7c3f2a0b5e41
Revises: 6b2e1d9a4f30
Create Date: 2026-09-23 19:41:51.507516

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7c3f2a0b5e41'
down_revision: Union[str, Sequence[str], None] = '6b2e1d9a4f30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Existing event times are unknown. Add NULL first; the default applies only
    # to future inserts after the batch rebuild, never to historical approvals.
    op.add_column('order_intents', sa.Column('created_received_at', sa.DateTime(), nullable=True))
    op.add_column('dataset_snapshots', sa.Column('source_metadata_json', sa.JSON(), nullable=True))
    op.create_table('payment_evidence',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('event_key', sa.String(length=100), nullable=False),
    sa.Column('entitlement_hash', sa.String(length=64), nullable=False),
    sa.Column('payment_date', sa.String(length=20), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('evidence_json', sa.JSON(), nullable=False),
    sa.Column('record_hash', sa.String(length=64), nullable=False),
    sa.Column('recorded_by', sa.String(length=100), nullable=False),
    sa.Column('recorded_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('supersedes_evidence_id', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['supersedes_evidence_id'], ['payment_evidence.id'], name=op.f('fk_payment_evidence_supersedes_evidence_id_payment_evidence')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_payment_evidence')),
    sa.UniqueConstraint('record_hash', name=op.f('uq_payment_evidence_record_hash'))
    )
    op.create_table('research_policies',
    sa.Column('policy_version', sa.String(length=80), nullable=False),
    sa.Column('research_family', sa.String(length=100), nullable=False),
    sa.Column('policy_hash', sa.String(length=64), nullable=False),
    sa.Column('policy_json', sa.JSON(), nullable=False),
    sa.Column('status', sa.String(length=20), server_default='draft', nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('approved_by', sa.String(length=100), nullable=True),
    sa.Column('approved_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('policy_version', name=op.f('pk_research_policies')),
    sa.UniqueConstraint('policy_hash', name=op.f('uq_research_policies_policy_hash'))
    )
    with op.batch_alter_table('research_policies', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_research_policies_research_family'), ['research_family'], unique=False)

    op.create_table('risk_liquidation_batches',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('account_id', sa.Integer(), nullable=False),
    sa.Column('risk_incident_id', sa.Integer(), nullable=True),
    sa.Column('strategy_version', sa.String(length=40), nullable=False),
    sa.Column('runtime_hash', sa.String(length=64), nullable=False),
    sa.Column('execution_session', sa.String(length=20), nullable=False),
    sa.Column('approval_deadline', sa.DateTime(), nullable=False),
    sa.Column('status', sa.String(length=32), nullable=False),
    sa.Column('version', sa.Integer(), server_default='1', nullable=False),
    sa.Column('generation', sa.Integer(), server_default='1', nullable=False),
    sa.Column('supersedes_batch_id', sa.Integer(), nullable=True),
    sa.Column('account_before_json', sa.JSON(), nullable=False),
    sa.Column('execution_payload_json', sa.JSON(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('recorded_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('terminal_reason', sa.String(), nullable=True),
    sa.ForeignKeyConstraint(['account_id'], ['paper_accounts.id'], name=op.f('fk_risk_liquidation_batches_account_id_paper_accounts')),
    sa.ForeignKeyConstraint(['risk_incident_id'], ['risk_incidents.id'], name=op.f('fk_risk_liquidation_batches_risk_incident_id_risk_incidents')),
    sa.ForeignKeyConstraint(['strategy_version'], ['strategy_versions.version'], name=op.f('fk_risk_liquidation_batches_strategy_version_strategy_versions')),
    sa.ForeignKeyConstraint(['supersedes_batch_id'], ['risk_liquidation_batches.id'], name=op.f('fk_risk_liquidation_batches_supersedes_batch_id_risk_liquidation_batches')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_risk_liquidation_batches'))
    )
    with op.batch_alter_table('risk_liquidation_batches', schema=None) as batch_op:
        batch_op.create_index('uq_risk_liquidation_active_account', ['account_id'], unique=True, sqlite_where=sa.text("status IN ('DRAFTED','APPROVED','PARTIAL')"), postgresql_where=sa.text("status IN ('DRAFTED','APPROVED','PARTIAL')"))

    op.create_table('execution_batch_events',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('account_id', sa.Integer(), nullable=False),
    sa.Column('paper_cycle_id', sa.Integer(), nullable=True),
    sa.Column('liquidation_batch_id', sa.Integer(), nullable=True),
    sa.Column('operation', sa.String(length=40), nullable=False),
    sa.Column('from_status', sa.String(length=32), nullable=True),
    sa.Column('to_status', sa.String(length=32), nullable=True),
    sa.Column('event_at', sa.DateTime(), nullable=False),
    sa.Column('received_at', sa.DateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
    sa.Column('actor', sa.String(length=100), nullable=True),
    sa.Column('reason', sa.String(), nullable=True),
    sa.Column('idempotency_key', sa.String(length=200), nullable=False),
    sa.ForeignKeyConstraint(['account_id'], ['paper_accounts.id'], name=op.f('fk_execution_batch_events_account_id_paper_accounts')),
    sa.ForeignKeyConstraint(['liquidation_batch_id'], ['risk_liquidation_batches.id'], name=op.f('fk_execution_batch_events_liquidation_batch_id_risk_liquidation_batches')),
    sa.ForeignKeyConstraint(['paper_cycle_id'], ['paper_cycles.id'], name=op.f('fk_execution_batch_events_paper_cycle_id_paper_cycles')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_execution_batch_events')),
    sa.UniqueConstraint('idempotency_key', name=op.f('uq_execution_batch_events_idempotency_key'))
    )
    with op.batch_alter_table('admission_runs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('research_policy_version', sa.String(length=80), nullable=True))
        batch_op.add_column(sa.Column('research_family', sa.String(length=100), nullable=True))
        batch_op.add_column(sa.Column('protocol_hash', sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column('research_start', sa.String(length=20), nullable=True))
        batch_op.add_column(sa.Column('research_end', sa.String(length=20), nullable=True))
        batch_op.add_column(sa.Column('holdout_start', sa.String(length=20), nullable=True))
        batch_op.add_column(sa.Column('holdout_end', sa.String(length=20), nullable=True))
        batch_op.add_column(sa.Column('resumed_from_run_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_admission_runs_research_family'), ['research_family'], unique=False)
        batch_op.create_foreign_key(batch_op.f('fk_admission_runs_research_policy_version_research_policies'), 'research_policies', ['research_policy_version'], ['policy_version'])
        batch_op.create_foreign_key(batch_op.f('fk_admission_runs_resumed_from_run_id_admission_runs'), 'admission_runs', ['resumed_from_run_id'], ['id'])

    with op.batch_alter_table('data_quality_decisions', schema=None) as batch_op:
        batch_op.add_column(sa.Column('dependency_spec_json', sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column('dependency_hash', sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column('inherited_from_decision_id', sa.Integer(), nullable=True))
        batch_op.create_foreign_key(batch_op.f('fk_data_quality_decisions_inherited_from_decision_id_data_quality_decisions'), 'data_quality_decisions', ['inherited_from_decision_id'], ['id'])

    with op.batch_alter_table('order_intents', schema=None) as batch_op:
        batch_op.add_column(sa.Column('account_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('liquidation_batch_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('approved_received_at', sa.DateTime(), nullable=True))
        batch_op.alter_column('created_received_at', existing_type=sa.DateTime(), server_default=sa.func.current_timestamp())
        batch_op.add_column(sa.Column('version', sa.Integer(), server_default='1', nullable=False))
        batch_op.create_foreign_key(batch_op.f('fk_order_intents_liquidation_batch_id_risk_liquidation_batches'), 'risk_liquidation_batches', ['liquidation_batch_id'], ['id'])
        batch_op.create_foreign_key(batch_op.f('fk_order_intents_account_id_paper_accounts'), 'paper_accounts', ['account_id'], ['id'])

    with op.batch_alter_table('paper_accounts', schema=None) as batch_op:
        batch_op.add_column(sa.Column('high_water_close_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('risk_epoch', sa.Integer(), server_default='0', nullable=False))

    with op.batch_alter_table('paper_cycles', schema=None) as batch_op:
        batch_op.add_column(sa.Column('account_ref', sa.String(length=80), nullable=True))
        batch_op.drop_constraint(batch_op.f('uq_paper_cycles_environment_strategy_session'), type_='unique')
        batch_op.create_unique_constraint('uq_paper_cycles_signal_decision_id', ['signal_decision_id'])

    with op.batch_alter_table('reconciliations', schema=None) as batch_op:
        batch_op.add_column(sa.Column('liquidation_batch_id', sa.Integer(), nullable=True))
        batch_op.create_foreign_key(batch_op.f('fk_reconciliations_liquidation_batch_id_risk_liquidation_batches'), 'risk_liquidation_batches', ['liquidation_batch_id'], ['id'])

    with op.batch_alter_table('risk_incidents', schema=None) as batch_op:
        batch_op.add_column(sa.Column('notification_next_attempt_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('notification_claimed_until', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('notification_claim_token', sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column('incident_key', sa.String(length=64), nullable=True))
        batch_op.create_unique_constraint(batch_op.f('uq_risk_incidents_incident_key'), ['incident_key'])

    with op.batch_alter_table('signal_decisions', schema=None) as batch_op:
        batch_op.add_column(sa.Column('account_ref', sa.String(length=80), nullable=True))
        batch_op.add_column(sa.Column('revision', sa.Integer(), server_default='0', nullable=False))
        batch_op.add_column(sa.Column('supersedes_decision_id', sa.Integer(), nullable=True))
        batch_op.drop_constraint(batch_op.f('uq_signal_decisions_environment_strategy_session'), type_='unique')
        batch_op.create_unique_constraint('uq_signal_decisions_account_session_revision', ['environment', 'strategy_version', 'signal_session', 'account_ref', 'revision'])
        batch_op.create_foreign_key(batch_op.f('fk_signal_decisions_supersedes_decision_id_signal_decisions'), 'signal_decisions', ['supersedes_decision_id'], ['id'])

    with op.batch_alter_table('strategy_versions', schema=None) as batch_op:
        batch_op.add_column(sa.Column('research_policy_version', sa.String(length=80), nullable=True))
        batch_op.create_foreign_key(batch_op.f('fk_strategy_versions_research_policy_version_research_policies'), 'research_policies', ['research_policy_version'], ['policy_version'])

    with op.batch_alter_table('validation_runs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('observation_mode', sa.String(length=30), nullable=True))

    # ### end Alembic commands ###


def downgrade() -> None:
    """Only an unused upgrade can be reversed without losing evidence."""
    connection = op.get_bind()
    for table in ('payment_evidence', 'research_policies', 'risk_liquidation_batches', 'execution_batch_events'):
        if connection.scalar(sa.text(f'SELECT COUNT(*) FROM {table}')):
            raise RuntimeError('Cannot discard round-two evidence; roll forward or restore a consistent backup and replay.')
    populated = (
        ('dataset_snapshots', 'source_metadata_json IS NOT NULL'),
        ('order_intents', 'created_received_at IS NOT NULL OR approved_received_at IS NOT NULL'),
        ('data_quality_decisions', 'dependency_hash IS NOT NULL'),
        ('signal_decisions', 'revision > 0 OR account_ref IS NOT NULL'),
        ('validation_runs', 'observation_mode IS NOT NULL'),
        ('paper_accounts', 'risk_epoch > 0 OR high_water_close_id IS NOT NULL'),
    )
    for table, predicate in populated:
        if connection.scalar(sa.text(f'SELECT COUNT(*) FROM {table} WHERE {predicate}')):
            raise RuntimeError('Cannot discard round-two runtime evidence; use a consistent backup or roll forward.')
    with op.batch_alter_table('dataset_snapshots') as batch_op:
        batch_op.drop_column('source_metadata_json')
    with op.batch_alter_table('validation_runs', schema=None) as batch_op:
        batch_op.drop_column('observation_mode')

    with op.batch_alter_table('strategy_versions', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_strategy_versions_research_policy_version_research_policies'), type_='foreignkey')
        batch_op.drop_column('research_policy_version')

    with op.batch_alter_table('signal_decisions', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_signal_decisions_supersedes_decision_id_signal_decisions'), type_='foreignkey')
        batch_op.drop_constraint('uq_signal_decisions_account_session_revision', type_='unique')
        batch_op.create_unique_constraint(batch_op.f('uq_signal_decisions_environment_strategy_session'), ['environment', 'strategy_version', 'signal_session'])
        batch_op.drop_column('supersedes_decision_id')
        batch_op.drop_column('revision')
        batch_op.drop_column('account_ref')

    with op.batch_alter_table('risk_incidents', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('uq_risk_incidents_incident_key'), type_='unique')
        batch_op.drop_column('incident_key')
        batch_op.drop_column('notification_claim_token')
        batch_op.drop_column('notification_claimed_until')
        batch_op.drop_column('notification_next_attempt_at')

    with op.batch_alter_table('reconciliations', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_reconciliations_liquidation_batch_id_risk_liquidation_batches'), type_='foreignkey')
        batch_op.drop_column('liquidation_batch_id')

    with op.batch_alter_table('paper_cycles', schema=None) as batch_op:
        batch_op.drop_constraint('uq_paper_cycles_signal_decision_id', type_='unique')
        batch_op.create_unique_constraint(batch_op.f('uq_paper_cycles_environment_strategy_session'), ['environment', 'strategy_version', 'signal_session'])
        batch_op.drop_column('account_ref')

    with op.batch_alter_table('paper_accounts', schema=None) as batch_op:
        batch_op.drop_column('risk_epoch')
        batch_op.drop_column('high_water_close_id')

    with op.batch_alter_table('order_intents', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_order_intents_account_id_paper_accounts'), type_='foreignkey')
        batch_op.drop_constraint(batch_op.f('fk_order_intents_liquidation_batch_id_risk_liquidation_batches'), type_='foreignkey')
        batch_op.drop_column('version')
        batch_op.drop_column('created_received_at')
        batch_op.drop_column('approved_received_at')
        batch_op.drop_column('liquidation_batch_id')
        batch_op.drop_column('account_id')

    with op.batch_alter_table('data_quality_decisions', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_data_quality_decisions_inherited_from_decision_id_data_quality_decisions'), type_='foreignkey')
        batch_op.drop_column('inherited_from_decision_id')
        batch_op.drop_column('dependency_hash')
        batch_op.drop_column('dependency_spec_json')

    with op.batch_alter_table('admission_runs', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_admission_runs_resumed_from_run_id_admission_runs'), type_='foreignkey')
        batch_op.drop_constraint(batch_op.f('fk_admission_runs_research_policy_version_research_policies'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_admission_runs_research_family'))
        batch_op.drop_column('resumed_from_run_id')
        batch_op.drop_column('holdout_end')
        batch_op.drop_column('holdout_start')
        batch_op.drop_column('research_end')
        batch_op.drop_column('research_start')
        batch_op.drop_column('protocol_hash')
        batch_op.drop_column('research_family')
        batch_op.drop_column('research_policy_version')

    op.drop_table('execution_batch_events')
    with op.batch_alter_table('risk_liquidation_batches', schema=None) as batch_op:
        batch_op.drop_index('uq_risk_liquidation_active_account', sqlite_where=sa.text("status IN ('DRAFTED','APPROVED','PARTIAL')"), postgresql_where=sa.text("status IN ('DRAFTED','APPROVED','PARTIAL')"))

    op.drop_table('risk_liquidation_batches')
    with op.batch_alter_table('research_policies', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_research_policies_research_family'))

    op.drop_table('research_policies')
    op.drop_table('payment_evidence')
    # ### end Alembic commands ###
