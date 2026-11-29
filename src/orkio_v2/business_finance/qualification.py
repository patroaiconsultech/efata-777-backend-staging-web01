"""EFATA-DG05 C03: pure laboratory qualification, no permissions or funding actions."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from .engine import CTX, D, ZERO, ONE, money, validate, npv, irr
from .advanced import AdvancedAssumptions, ModelRun, FinancialLedger, digest, required_fields, project_advanced

VERSION = 'dg05.qualification.v0.3-proposed'


def _text(value, limit=2000):
    if type(value) is not str or not value.strip() or len(value) > limit:
        raise ValueError('invalid text')


@dataclass(frozen=True)
class BusinessBrief:
    name: str
    objective: str
    customer_segment: str
    geography: str
    constraints: tuple[str, ...]
    version: str = VERSION

    def __post_init__(self):
        for value in (self.name, self.objective, self.customer_segment, self.geography):
            _text(value)
        if self.version != VERSION or type(self.constraints) is not tuple or len(self.constraints) > 30:
            raise ValueError('invalid brief')
        for value in self.constraints:
            _text(value)


def verify_ledger(a: AdvancedAssumptions, run: ModelRun):
    """Independent row checks against schedules and accrual identities, not statutory audit."""
    if type(a) is not AdvancedAssumptions or type(run) is not ModelRun:
        raise ValueError('invalid model type')
    b = a.base
    if (run.scenario not in ('base','pessimistic','optimistic') or run.version != a.version
        or run.assumptions_sha256 != digest(a) or type(run.ledger) is not tuple or len(run.ledger) != b.months
        or run.approval_status != 'HUMAN_REVIEW_REQUIRED'):
        raise ValueError('invalid model provenance or decision')
    missing = tuple(sorted(required_fields()-{k for k,_ in a.bindings}))
    if run.missing_evidence != missing or run.evidence_status != ('INSUFFICIENT_EVIDENCE' if missing else 'REFERENCES_DECLARED_NOT_VERIFIED'):
        raise ValueError('invalid evidence claim')
    with localcontext(CTX):
        cash = equity = b.opening_equity
        customers = b.opening_customers
        ar = ap = ppe = debt = ZERO
        revenues, costs = [], []
        gaps = []
        for i,r in enumerate(run.ledger):
            if type(r) is not FinancialLedger or type(r.month) is not int or r.month != i+1:
                raise ValueError('invalid ledger row')
            for k,v in vars(r).items():
                if k != 'month' and (type(v) is not Decimal or not v.is_finite()):
                    raise ValueError('invalid ledger number')
            customers = (customers*(ONE-b.churn)+b.monthly_new_customers).quantize(D('.000001'))
            factor = (ONE+b.inflation)**i
            rev, vc, fc = (money(x*factor) for x in (customers*b.price,customers*b.variable_cost,b.fixed_cost))
            revenues.append(rev); costs.append(vc+fc)
            rec = revenues[i-a.receivable_lag] if i>=a.receivable_lag else ZERO
            paid = costs[i-a.payable_lag] if i>=a.payable_lag else ZERO
            capex = money(b.monthly_capex*factor)
            dep = min(money(b.depreciation),ppe+capex)
            draw,principal,injection = a.debt_draws[i],a.principal_payments[i],a.equity_injections[i]
            interest = money((debt+draw)*a.monthly_interest)
            ebitda = rev-vc-fc
            tax = money(max(ZERO,ebitda-dep-interest)*b.profit_tax)
            profit = ebitda-dep-interest-tax
            ocf = rec-paid-interest-tax; icf = -capex; fcf = draw-principal+injection
            next_ar = ar+rev-rec; next_ap = ap+vc+fc-paid
            next_cash = cash+ocf+icf+fcf; next_ppe = ppe+capex-dep
            next_debt = debt+draw-principal; next_equity = equity+profit+injection
            gap = max(ZERO,-next_cash)
            expected = dict(customers=customers,revenue=rev,variable_cost=vc,fixed_cost=fc,ebitda=ebitda,
                depreciation=dep,interest=interest,profit_tax=tax,net_income=profit,opening_cash=cash,
                receipts=rec,operating_payments=paid,operating_cash_flow=ocf,investing_cash_flow=icf,
                debt_draw=draw,principal_payment=principal,equity_injection=injection,financing_cash_flow=fcf,
                closing_cash=next_cash,receivables=next_ar,payables=next_ap,fixed_assets=next_ppe,debt=next_debt,
                equity=next_equity,funding_gap=gap,working_capital=next_ar-next_ap)
            for k,v in expected.items():
                if getattr(r,k)!=v:
                    raise ValueError(f'ledger mismatch month {i+1}: {k}')
            if (r.assets != r.liabilities+r.equity or min(next_ar,next_ap,next_ppe,next_debt)<ZERO
                or ocf != profit+dep-(next_ar-ar)+(next_ap-ap)):
                raise ValueError('accounting reconciliation failed')
            cash,ar,ap,ppe,debt,equity = next_cash,next_ar,next_ap,next_ppe,next_debt,next_equity
            gaps.append(gap)
        if run.liquidity_status != ('UNFUNDED_SHORTFALL' if any(gaps) else 'NO_PROJECTED_SHORTFALL'):
            raise ValueError('liquidity mismatch')
    return digest(run)


@dataclass(frozen=True)
class ValuationInputs:
    """Separate explicitly provided project cash flows; not financing or ledger cash balances."""
    currency: str
    monthly_discount: Decimal
    project_cashflows: tuple[Decimal, ...]
    methodology: str
    assumption_reference: str

    def __post_init__(self):
        if self.currency not in ('BRL','USD','EUR') or type(self.project_cashflows) is not tuple or len(self.project_cashflows)<2:
            raise ValueError('invalid valuation input')
        _text(self.methodology); _text(self.assumption_reference)
        validate(self.monthly_discount,ZERO,ONE)
        npv(self.monthly_discount,self.project_cashflows)
        if self.project_cashflows[0]>=ZERO:
            raise ValueError('explicit initial project outlay required')


@dataclass(frozen=True)
class FinancialProjection:
    version: str
    scenario: str
    currency: str
    months: int
    assumptions_sha256: str
    model_sha256: str
    closing_cash: Decimal
    total_revenue: Decimal
    total_net_income: Decimal
    peak_funding_gap: Decimal
    evidence_status: str
    valuation_sha256: str | None
    project_npv: Decimal | None
    monthly_irr: Decimal | None
    irr_status: str
    decision: str = 'HUMAN_REVIEW_REQUIRED'
    financial_execution_authorized: bool = False


def qualify(a: AdvancedAssumptions, run: ModelRun, as_of: date, valuation: ValuationInputs | None = None):
    if type(as_of) is not date or any(e.as_of>as_of for e in a.evidence):
        raise ValueError('invalid as_of or future evidence')
    sha = verify_ledger(a,run)
    if valuation is not None and (type(valuation) is not ValuationInputs or valuation.currency != a.base.currency or len(valuation.project_cashflows)!=a.base.months+1):
        raise ValueError('valuation currency/horizon mismatch')
    with localcontext(CTX):
        val = npv(valuation.monthly_discount,valuation.project_cashflows) if valuation else None
        rate = irr(valuation.project_cashflows) if valuation else None
        return FinancialProjection(VERSION,run.scenario,a.base.currency,a.base.months,digest(a),sha,
            run.ledger[-1].closing_cash,sum((r.revenue for r in run.ledger),ZERO),sum((r.net_income for r in run.ledger),ZERO),
            max(r.funding_gap for r in run.ledger),run.evidence_status,digest(valuation) if valuation else None,val,rate,
            'NOT_PROVIDED' if valuation is None else 'UNDEFINED_OR_OUT_OF_RANGE' if rate is None else 'CONVENTIONAL_MONTHLY_IRR')


@dataclass(frozen=True)
class BusinessPlan:
    version: str
    brief: BusinessBrief
    projection: FinancialProjection
    as_of: date
    market_status: str = 'INSUFFICIENT_EVIDENCE'
    status: str = 'DRAFT_HUMAN_REVIEW_REQUIRED'
    financial_execution_authorized: bool = False


def build_business_plan(brief: BusinessBrief, a: AdvancedAssumptions, scenario: str, as_of: date, valuation: ValuationInputs | None = None):
    """Build structured draft; no market research, LLM, IO, approval or persistence."""
    if type(brief) is not BusinessBrief:
        raise ValueError('invalid brief')
    return BusinessPlan(VERSION,brief,qualify(a,project_advanced(scenario,a),as_of,valuation),as_of)
