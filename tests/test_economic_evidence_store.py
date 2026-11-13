from datetime import datetime, timezone

import pandas as pd
import pytest

from storage.db import create_all, create_db_engine
from storage.repositories.trusted_data import TrustedMarketDataRepository


def test_evidence_is_immutable_idempotent_and_revision_preserving():
    engine = create_db_engine('sqlite:///:memory:')
    create_all(engine)
    repo = TrustedMarketDataRepository(engine)
    terms = dict(ticker='XLF', recipient_ticker='XLRE', ex_date='2016-09-19', ratio=.139146)
    arguments = dict(kind='SECURITY_DISTRIBUTION', event_id='issuer-xlf-2016', terms=terms,
        documents=[dict(source_uri='https://issuer.example/notice', sha256='a' * 64)],
        recorded_by='fixture-reviewer', status='DRAFT')
    first = repo.record_economic_evidence(**arguments)
    assert repo.record_economic_evidence(**arguments) == first
    second = repo.record_economic_evidence(**{**arguments, 'status': 'VERIFIED'}, supersedes_id=first)
    rows = repo.list_economic_evidence()
    assert [row['id'] for row in rows] == [first, second]
    assert rows[0]['status'] == 'DRAFT'
    assert rows[1]['supersedes_id'] == first
    assert rows[1]['recorded_at'].tzinfo is not None
    assert repo.list_economic_evidence(known_at=datetime(2016, 9, 19, tzinfo=timezone.utc)) == []
    with pytest.raises(ValueError, match='revision|supersed'):
        repo.record_economic_evidence(**{**arguments, 'terms': {**terms, 'ratio': .2}})
    from sqlalchemy import update
    from storage.schema import economic_evidence
    with engine.begin() as conn:
        conn.execute(update(economic_evidence).where(economic_evidence.c.id == second).values(
            recorded_at=datetime(2016, 9, 16)))
    with pytest.raises(ValueError, match='clock hash'):
        repo.list_economic_evidence()


def test_security_distribution_has_stable_event_identity_and_strict_terms():
    from data.economic_models import SecurityDistribution
    action = SecurityDistribution('XLF', 'XLRE', pd.Timestamp('2016-09-19'), .139146,
                                  'issuer-xlf-2016', 'a' * 64)
    assert action.normalized().action_key == 'issuer-xlf-2016'
    assert action.action_type == 'security_distribution'
    with pytest.raises(ValueError):
        SecurityDistribution('XLF', 'XLRE', pd.Timestamp('NaT'), .139146,
                             'issuer-xlf-2016', 'a' * 64).normalized()
