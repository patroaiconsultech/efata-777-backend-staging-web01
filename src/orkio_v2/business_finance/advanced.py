"""EFATA-DG05 C02. Proposed internal financial model, no IO or funding actions."""
from dataclasses import dataclass, fields
from datetime import date
from decimal import Decimal, localcontext
from hashlib import sha256
import json
from .engine import AssumptionSet, CTX, D, ZERO, ONE, money, validate

VERSION = 'dg05.financial.v0.2-proposed'


@dataclass(frozen=True)
class EvidenceReference:
    evidence_id: str
    source: str
    as_of: date
    geography: str
    license: str
    reliability: str
    kind: str  # ASSUMPTION or OBSERVATION; never auto-certified

    def __post_init__(self):
        for x in (self.evidence_id, self.source, self.geography, self.license):
            if not isinstance(x, str) or not x.strip() or len(x) > 512:
                raise ValueError('invalid evidence metadata')
        if type(self.as_of) is not date or self.reliability not in ('LOW','MEDIUM','HIGH') or self.kind not in ('ASSUMPTION','OBSERVATION'):
            raise ValueError('invalid evidence classification')


@dataclass(frozen=True)
class AdvancedAssumptions:
    base: AssumptionSet
    receivable_lag: int
    payable_lag: int
    monthly_interest: Decimal
    debt_draws: tuple[Decimal, ...]
    principal_payments: tuple[Decimal, ...]
    equity_injections: tuple[Decimal, ...]
    evidence: tuple[EvidenceReference, ...] = ()
    bindings: tuple[tuple[str, str], ...] = ()
    version: str = VERSION

    def __post_init__(self):
        if type(self.base) is not AssumptionSet or self.version != VERSION:
            raise ValueError('invalid version/base')
        for lag in (self.receivable_lag, self.payable_lag):
            if type(lag) is not int or not 0 <= lag <= 12:
                raise ValueError('lag must be whole months 0..12')
        with localcontext(CTX):
            validate(self.monthly_interest, ZERO, ONE)
            for seq in (self.debt_draws, self.principal_payments, self.equity_injections):
                if type(seq) is not tuple or len(seq) != self.base.months:
                    raise ValueError('invalid schedule length/type')
                for v in seq:
                    validate(v)
                    if v != money(v):
                        raise ValueError('schedule must be in cents')
        if type(self.evidence) is not tuple or len(self.evidence) > 100 or any(type(e) is not EvidenceReference for e in self.evidence):
            raise ValueError('invalid evidence')
        ids = {e.evidence_id for e in self.evidence}
        if len(ids) != len(self.evidence):
            raise ValueError('duplicate evidence ID')
        if type(self.bindings) is not tuple or len(self.bindings) > len(required_fields()):
            raise ValueError('invalid bindings')
        seen = set()
        for pair in self.bindings:
            if type(pair) is not tuple or len(pair) != 2 or any(type(x) is not str for x in pair):
                raise ValueError('invalid binding')
            key, ref = pair
            if key not in required_fields() or key in seen or ref not in ids:
                raise ValueError('unknown/duplicate binding')
            seen.add(key)


def required_fields():
    return frozenset('base.' + f.name for f in fields(AssumptionSet) if f.name != 'version') | frozenset(('receivable_lag','payable_lag','monthly_interest','debt_draws','principal_payments','equity_injections'))


def _canonical(x):
    if isinstance(x, Decimal):
        return format(x, 'f')
    if isinstance(x, date):
        return x.isoformat()
    if isinstance(x, tuple):
        return [_canonical(v) for v in x]
    if hasattr(x, '__dataclass_fields__'):
        return {f.name: _canonical(getattr(x, f.name)) for f in fields(x)}
    return x


def digest(x):
    return sha256(json.dumps(_canonical(x), sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()


@dataclass(frozen=True)
class FinancialLedger:
    month: int
    customers: Decimal
    revenue: Decimal
    variable_cost: Decimal
    fixed_cost: Decimal
    ebitda: Decimal
    depreciation: Decimal
    interest: Decimal
    profit_tax: Decimal
    net_income: Decimal
    opening_cash: Decimal
    receipts: Decimal
    operating_payments: Decimal
    operating_cash_flow: Decimal
    investing_cash_flow: Decimal
    debt_draw: Decimal
    principal_payment: Decimal
    equity_injection: Decimal
    financing_cash_flow: Decimal
    closing_cash: Decimal  # signed net position; not statutory cash if negative
    receivables: Decimal
    payables: Decimal
    fixed_assets: Decimal
    debt: Decimal
    equity: Decimal
    funding_gap: Decimal
    working_capital: Decimal

    @property
    def assets(self):
        with localcontext(CTX):
            return self.closing_cash + self.receivables + self.fixed_assets

    @property
    def liabilities(self):
        with localcontext(CTX):
            return self.payables + self.debt


@dataclass(frozen=True)
class ModelRun:
    scenario: str
    assumptions_sha256: str
    ledger: tuple[FinancialLedger, ...]
    missing_evidence: tuple[str, ...]
    evidence_status: str
    liquidity_status: str
    version: str = VERSION
    approval_status: str = 'HUMAN_REVIEW_REQUIRED'


def project_advanced(name: str, a: AdvancedAssumptions) -> ModelRun:
    if name not in ('base','pessimistic','optimistic') or type(a) is not AdvancedAssumptions:
        raise ValueError('invalid scenario')
    b = a.base
    with localcontext(CTX):
        cash = equity = b.opening_equity
        customers = b.opening_customers
        ar = ap = ppe = debt = ZERO
        receipts_due, payments_due = {}, {}
        rows = []
        for i in range(b.months):
            m = i+1
            customers = (customers*(ONE-b.churn)+b.monthly_new_customers).quantize(D('.000001'))
            factor = (ONE+b.inflation)**i
            revenue = money(customers*b.price*factor)
            variable = money(customers*b.variable_cost*factor)
            fixed = money(b.fixed_cost*factor)
            cost = variable+fixed
            ebitda = revenue-cost
            receipts_due[m+a.receivable_lag] = revenue
            payments_due[m+a.payable_lag] = cost
            receipts = receipts_due.pop(m,ZERO)
            payments = payments_due.pop(m,ZERO)
            old_ar, old_ap = ar, ap
            ar += revenue-receipts
            ap += cost-payments
            capex = money(b.monthly_capex*factor)
            dep = min(money(b.depreciation),ppe+capex)
            ppe += capex-dep
            draw, principal, injection = a.debt_draws[i], a.principal_payments[i], a.equity_injections[i]
            if principal > debt+draw:
                raise ValueError(f'principal exceeds outstanding debt in month {m}')
            # Draw at start, repayment at end; interest paid monthly on opening debt + draw.
            interest = money((debt+draw)*a.monthly_interest)
            debt += draw-principal
            ebt = ebitda-dep-interest
            tax = money(max(ZERO,ebt)*b.profit_tax)
            profit = ebt-tax
            ocf = receipts-payments-interest-tax
            icf = -capex
            fcf = draw-principal+injection
            opening = cash
            cash += ocf+icf+fcf
            equity += profit+injection
            row = FinancialLedger(m,customers,revenue,variable,fixed,ebitda,dep,interest,tax,profit,opening,receipts,payments,ocf,icf,draw,principal,injection,fcf,cash,ar,ap,ppe,debt,equity,max(ZERO,-cash),ar-ap)
            if (row.assets != row.liabilities+equity or cash != opening+ocf+icf+fcf or ocf != profit+dep-(ar-old_ar)+(ap-old_ap) or min(ar,ap,ppe,debt)<ZERO):
                raise ArithmeticError('ledger reconciliation failed')
            rows.append(row)
        missing = tuple(sorted(required_fields()-{key for key,_ in a.bindings}))
        return ModelRun(name,digest(a),tuple(rows),missing,'INSUFFICIENT_EVIDENCE' if missing else 'REFERENCES_DECLARED_NOT_VERIFIED','UNFUNDED_SHORTFALL' if any(r.funding_gap for r in rows) else 'NO_PROJECTED_SHORTFALL')
