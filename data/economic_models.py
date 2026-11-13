"""Canonical economic events; vendor CorporateAction records remain untouched."""
from dataclasses import dataclass, replace
import math

import pandas as pd


ECONOMIC_VIEW_VERSION = 'economic_view_v1'
ALLOCATION_PENDING = 'CORPORATE_ACTION_ALLOCATION_PENDING'


@dataclass(frozen=True)
class SecurityCashSubstitution:
    """Exact account-specific cash-in-lieu fact; never an inferred redemption rate."""
    event_id: str
    action_key: str
    recipient_ticker: str
    quantity: float
    cash_amount: float
    payment_date: pd.Timestamp
    source: str
    revision: str
    account_ref: str

    def normalized(self) -> 'SecurityCashSubstitution':
        date = pd.Timestamp(self.payment_date)
        if pd.isna(date) or not math.isfinite(float(self.quantity)) or self.quantity <= 0:
            raise ValueError('Cash substitution requires a valid date and positive finite entitlement quantity.')
        if not math.isfinite(float(self.cash_amount)) or self.cash_amount <= 0:
            raise ValueError('Cash substitution requires an evidenced positive finite cash amount.')
        if not all(isinstance(value, str) and value.strip() for value in (self.event_id, self.action_key, self.recipient_ticker,
                                                    self.source, self.revision, self.account_ref)):
            raise ValueError('Cash substitution requires account, entitlement and source identities.')
        return replace(self, recipient_ticker=self.recipient_ticker.strip().upper(),
            payment_date=date.tz_localize(None).normalize(), quantity=float(self.quantity), cash_amount=float(self.cash_amount))

    @property
    def revision_hash(self) -> str:
        from dataclasses import asdict
        from research.runtime import canonical_hash
        material = asdict(self.normalized())
        material['payment_date'] = str(self.normalized().payment_date.date())
        return canonical_hash(material)


@dataclass(frozen=True)
class SecurityDistribution:
    ticker: str
    recipient_ticker: str
    ex_date: pd.Timestamp
    ratio: float
    event_id: str
    revision: str
    delivery_date: pd.Timestamp | None = None
    delivery_source: str | None = None
    delivery_rule: str = 'UNCONFIRMED'
    status: str = 'active'
    cost_basis_status: str = ALLOCATION_PENDING

    @property
    def action_type(self) -> str:
        return 'security_distribution'

    @property
    def action_key(self) -> str:
        return self.event_id

    @property
    def revision_hash(self) -> str:
        from hashlib import sha256
        import json
        action = self.normalized()
        material = dict(event_id=action.event_id, revision=action.revision,
            ticker=action.ticker, recipient_ticker=action.recipient_ticker,
            ex_date=str(action.ex_date.date()), ratio=action.ratio,
            delivery_date=None if action.delivery_date is None else str(action.delivery_date.date()),
            delivery_source=action.delivery_source, delivery_rule=action.delivery_rule,
            status=action.status, cost_basis_status=action.cost_basis_status)
        return sha256(json.dumps(material, sort_keys=True, allow_nan=False).encode()).hexdigest()

    def normalized(self) -> 'SecurityDistribution':
        ex = pd.Timestamp(self.ex_date)
        delivery = None if self.delivery_date is None else pd.Timestamp(self.delivery_date)
        if pd.isna(ex) or (delivery is not None and pd.isna(delivery)):
            raise ValueError('Security distribution requires valid dates.')
        ex = ex.tz_localize(None).normalize()
        if delivery is not None:
            delivery = delivery.tz_localize(None).normalize()
            if delivery < ex:
                raise ValueError('Security delivery cannot precede entitlement.')
        source, recipient = self.ticker.strip().upper(), self.recipient_ticker.strip().upper()
        if not source or not recipient or source == recipient:
            raise ValueError('Security distribution requires distinct source and recipient securities.')
        if not math.isfinite(float(self.ratio)) or self.ratio <= 0:
            raise ValueError('Security distribution ratio must be finite and positive.')
        if not self.event_id.strip() or not self.revision.strip():
            raise ValueError('Security distribution requires stable event and revision identities.')
        if self.delivery_rule not in {'UNCONFIRMED', 'EXACT_FRACTIONAL', 'WHOLE_SHARES_ONLY'}:
            raise ValueError('Unsupported security delivery rule.')
        if self.status not in {'active', 'revoked'} or self.cost_basis_status != ALLOCATION_PENDING:
            raise ValueError('Unsupported distribution status or unverified cost allocation.')
        return replace(self, ticker=source, recipient_ticker=recipient, ex_date=ex,
                       delivery_date=delivery, ratio=float(self.ratio))
