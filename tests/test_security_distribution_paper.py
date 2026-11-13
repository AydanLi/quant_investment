from datetime import datetime

import pandas as pd
import pytest
from sqlalchemy import select

from data.economic_models import SecurityDistribution, SecurityCashSubstitution
from storage.repositories.execution import ExecutionRepository
from storage.schema import paper_accounts, paper_account_actions
from tests.test_paper_cycle import ET, _engine


def account_fixture():
    engine = _engine()
    repo = ExecutionRepository(engine=engine)
    repo.initialize_account(account_ref='distribution', strategy_version='SV-001', initial_cash=10000,
        at=datetime(2016, 9, 16, 16, tzinfo=ET))
    with engine.begin() as conn:
        conn.execute(paper_accounts.update().where(paper_accounts.c.account_ref == 'distribution').values(
            positions_json={'XLF': {'quantity': 100., 'mark_price': 25.}}, settled_cash=7500.,
            available_cash=7500., accounting_state_json={'started_session': '2016-09-16',
                'quantities': {'XLF': 100.}, 'average_costs': {'XLF': 20.}, 'settled_cash': 7500.}))
    return engine, repo


def test_persisted_entitlement_delivery_and_marks_are_atomic_and_restart_safe():
    engine, repo = account_fixture()
    event = SecurityDistribution('XLF', 'XLRE', pd.Timestamp('2016-09-19'), .139146,
        'issuer-xlf', 'fixture-reviewed', delivery_date=pd.Timestamp('2016-09-22'),
        delivery_source='fixture-issuer', delivery_rule='EXACT_FRACTIONAL')
    at = datetime(2016, 9, 19, 9, 30, tzinfo=ET)
    with pytest.raises(ValueError, match='mark|price'):
        repo.process_corporate_actions('distribution', actions=[event], session='2016-09-19', at=at)
    with engine.connect() as conn:
        assert conn.execute(select(paper_account_actions)).first() is None
    account = repo.process_corporate_actions('distribution', actions=[event], session='2016-09-19',
        at=at, valuation_prices={'XLF': 21., 'XLRE': 30.})
    assert account.nav == pytest.approx(7500 + 2100 + 13.9146 * 30)
    assert account.available_cash == 7500.
    assert 'XLRE' not in account.positions
    assert account.security_receivable_value == pytest.approx(13.9146 * 30)
    repo = ExecutionRepository(engine=engine)
    repo.process_corporate_actions('distribution', actions=[event], session='2016-09-22',
        at=datetime(2016, 9, 22, 9, 30, tzinfo=ET), valuation_prices={'XLF': 21., 'XLRE': 31.})
    delivered = repo.process_corporate_actions('distribution', actions=[event], session='2016-09-22',
        at=datetime(2016, 9, 22, 16, tzinfo=ET), phase='CLOSE', valuation_prices={'XLF': 21., 'XLRE': 31.})
    assert delivered.positions['XLRE'].quantity == pytest.approx(13.9146)
    assert delivered.nav == pytest.approx(7500 + 2100 + 13.9146 * 31)
    assert delivered.security_receivable_value == 0.
    repeated = repo.process_corporate_actions('distribution', actions=[event], session='2016-09-22',
        at=datetime(2016, 9, 22, 16, tzinfo=ET), phase='CLOSE', valuation_prices={'XLF': 21., 'XLRE': 31.})
    assert repeated.nav == delivered.nav
    with engine.connect() as conn:
        assert len(conn.execute(select(paper_account_actions)).all()) == 2


def test_cash_substitution_is_account_specific_restricted_and_idempotent():
    engine, repo = account_fixture()
    event = SecurityDistribution('XLF', 'XLRE', pd.Timestamp('2016-09-19'), .139146,
                                 'issuer-xlf', 'fixture-reviewed')
    repo.process_corporate_actions('distribution', actions=[event], session='2016-09-19',
        at=datetime(2016, 9, 19, 9, 30, tzinfo=ET), valuation_prices={'XLF': 21., 'XLRE': 30.})
    fact = SecurityCashSubstitution('receipt-1', 'issuer-xlf', 'XLRE', 13.9146, 417.438,
        pd.Timestamp('2016-09-22'), 'fixture-account-statement', 'fixture-reviewed', 'distribution')
    arguments = dict(actions=[event], session='2016-09-22', phase='CLOSE',
        at=datetime(2016, 9, 22, 16, tzinfo=ET), valuation_prices={'XLF': 21., 'XLRE': 30.},
        cash_substitutions=[fact])
    before = repo.get_account('distribution')
    paid = repo.process_corporate_actions('distribution', **arguments)
    assert paid.nav == pytest.approx(before.nav)
    assert paid.settled_cash == pytest.approx(7917.438)
    assert paid.available_cash == 7500.
    assert paid.security_receivable_value == 0.
    assert repo.process_corporate_actions('distribution', **arguments).settled_cash == paid.settled_cash
    usable = repo.process_corporate_actions('distribution', actions=[event], session='2016-09-23',
        at=datetime(2016, 9, 23, 9, 30, tzinfo=ET), cash_substitutions=[fact],
        valuation_prices={'XLF': 21., 'XLRE': 30.})
    assert usable.available_cash == pytest.approx(7917.438)
    with engine.connect() as conn:
        journal = conn.execute(select(paper_account_actions).where(paper_account_actions.c.phase == 'CASH_SUBSTITUTION')).mappings().all()
    assert len(journal) == 1
    assert journal[0]['payload_json']['state_before']['security_receivables']
    from dataclasses import replace
    from copy import deepcopy
    from execution.oms import reconcile_account
    changed_state = deepcopy(paid.accounting_state)
    changed_state['security_cash_substitutions'][0]['available_from_session'] = '2016-09-26'
    reconciliation = reconcile_account(account=replace(paid, accounting_state=changed_state), expected_account=paid)
    assert not reconciliation.matched
    assert 'SECURITY_ENTITLEMENT_MISMATCH' in reconciliation.reasons


@pytest.mark.parametrize('phase,at', [('OPEN', datetime(2016, 9, 16, 16, tzinfo=ET)),
                                    ('CLOSE', datetime(2016, 9, 19, 9, 30, tzinfo=ET))])
def test_public_action_posting_cannot_backfill_future_entitlements_or_early_close(phase, at):
    engine, repo = account_fixture()
    event = SecurityDistribution('XLF', 'XLRE', pd.Timestamp('2016-09-19'), .139146,
                                 'issuer-xlf', 'fixture-reviewed')
    with pytest.raises(ValueError, match='later|close'):
        repo.process_corporate_actions('distribution', actions=[event], session='2016-09-19', phase=phase,
            at=at, valuation_prices={'XLF': 21., 'XLRE': 30.})
    with engine.connect() as conn:
        assert conn.execute(select(paper_account_actions)).first() is None
