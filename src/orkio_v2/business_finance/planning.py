"""EFATA-DG05 R04: pure planning consumer, no IO, IAM or financial execution."""
from dataclasses import dataclass, fields, is_dataclass
from datetime import date
from decimal import Decimal, localcontext
import json
from hashlib import sha256
from .engine import CTX, ZERO, ONE, npv
from .advanced import AdvancedAssumptions, project_advanced
from .qualification import BusinessBrief, ValuationInputs, FinancialProjection, qualify

VERSION = 'dg05.business-plan.v0.4-proposed'
SCENARIOS = ('pessimistic', 'base', 'optimistic')

@dataclass(frozen=True)
class ScenarioInput:
    scenario: str
    assumptions: AdvancedAssumptions
    valuation: ValuationInputs
    valuation_evidence_id: str

@dataclass(frozen=True)
class ScenarioPlan:
    projection: FinancialProjection
    ledger: tuple
    assumptions: AdvancedAssumptions
    valuation: ValuationInputs
    valuation_evidence_id: str
    dcf_future_flows: Decimal
    simple_payback_month: int | None
    discounted_payback_month: int | None
    feasibility: str
    valuation_evidence_status: str

@dataclass(frozen=True)
class PortfolioPlan:
    brief: BusinessBrief
    as_of: date
    scenarios: tuple[ScenarioPlan, ...]
    version: str = VERSION
    status: str = 'DRAFT_HUMAN_REVIEW_REQUIRED'
    data_status: str = 'PROJECTED_NOT_ACTUAL'
    market_status: str = 'INSUFFICIENT_EVIDENCE'
    financial_execution_authorized: bool = False


def _payback(flows, rate):
    # First month-end at which cumulative flow stays nonnegative through horizon.
    total = ZERO
    cumulative = []
    for i, flow in enumerate(flows):
        total += flow / (ONE + rate)**i
        cumulative.append(total)
    if cumulative[-1] < ZERO:
        return None
    return 1 + max(i for i,v in enumerate(cumulative) if v < ZERO)


def build_plan(brief: BusinessBrief, scenarios: tuple[ScenarioInput, ...], as_of: date) -> PortfolioPlan:
    """All inputs explicit; no forecast ranking, market research or approval implied."""
    if type(brief) is not BusinessBrief or type(as_of) is not date or type(scenarios) is not tuple or len(scenarios) != 3:
        raise ValueError('invalid plan inputs')
    if any(type(s) is not ScenarioInput or type(s.assumptions) is not AdvancedAssumptions or type(s.valuation) is not ValuationInputs for s in scenarios):
        raise ValueError('invalid scenario input')
    if {s.scenario for s in scenarios} != set(SCENARIOS):
        raise ValueError('exactly three distinct named scenarios required')
    if any(s.assumptions.base.months != 60 for s in scenarios) or len({s.assumptions.base.currency for s in scenarios}) != 1:
        raise ValueError('common currency and 60 months required')
    results = []
    with localcontext(CTX):
        for name in SCENARIOS:
            s = next(s for s in scenarios if s.scenario == name)
            a, v = s.assumptions, s.valuation
            if v.monthly_discount != a.base.monthly_discount:
                raise ValueError('discount rate differs from assumptions')
            if type(s.valuation_evidence_id) is not str or not s.valuation_evidence_id.strip():
                raise ValueError('valuation evidence reference required')
            ref = next((e for e in a.evidence if e.evidence_id == s.valuation_evidence_id), None)
            if ref is None or v.assumption_reference != ref.evidence_id:
                raise ValueError('valuation evidence not bound to assumptions')
            run = project_advanced(name, a)
            q = qualify(a, run, as_of, v)
            flows = v.project_cashflows
            dcf = npv(v.monthly_discount, (ZERO,) + flows[1:])
            if q.peak_funding_gap > ZERO:
                state = 'UNFUNDED_SHORTFALL'
            elif q.evidence_status == 'INSUFFICIENT_EVIDENCE':
                state = 'INSUFFICIENT_EVIDENCE'
            elif q.project_npv < ZERO:
                state = 'NEGATIVE_PROJECT_NPV'
            else:
                state = 'CONDITIONAL_REVIEW_REQUIRED'
            results.append(ScenarioPlan(q, run.ledger, a, v, ref.evidence_id, dcf,
                _payback(flows, ZERO), _payback(flows, v.monthly_discount), state,
                'REFERENCE_DECLARED_NOT_VERIFIED'))
    return PortfolioPlan(brief, as_of, tuple(results))


def _wire(value):
    if isinstance(value, Decimal):
        if not value.is_finite(): raise ValueError('nonfinite wire value')
        return format(value, 'f')
    if type(value) is date: return value.isoformat()
    if is_dataclass(value): return {f.name: _wire(getattr(value,f.name)) for f in fields(value)}
    if type(value) is tuple: return [_wire(x) for x in value]
    if value is None or type(value) in (str, int, bool): return value
    raise ValueError('unsupported wire value')


def export_plan(plan: PortfolioPlan) -> tuple[str, str]:
    """Canonical JSON, receipt is a digest, not a signature or authorization."""
    if type(plan) is not PortfolioPlan:
        raise ValueError('invalid plan')
    # Recompute from inputs: do not export a mutated result as qualified.
    rebuilt = build_plan(plan.brief, tuple(ScenarioInput(s.projection.scenario, s.assumptions,
        s.valuation, s.valuation_evidence_id) for s in plan.scenarios), plan.as_of)
    if plan != rebuilt:
        raise ValueError('plan provenance mismatch')
    payload = json.dumps(_wire(plan), ensure_ascii=True, sort_keys=True, separators=(',', ':'))
    return payload, sha256(payload.encode()).hexdigest()


def mission_contribution(brief: BusinessBrief, scenarios: tuple[ScenarioInput, ...], as_of: date) -> tuple[str, str]:
    """DG02 lab handler output; server chooses registry, not client. No grants created here."""
    plan = build_plan(brief, scenarios, as_of)
    _, receipt = export_plan(plan)
    # Send only summary; full plan stays with caller. No claim of persisted artifact.
    summary = {'version': VERSION, 'plan_sha256': receipt, 'data_status': plan.data_status,
               'status': plan.status, 'market_status': plan.market_status,
               'financial_execution_authorized': False, 'artifact_persisted': False,
               'scenarios': [{'projection': _wire(s.projection), 'feasibility': s.feasibility,
                              'dcf_future_flows': _wire(s.dcf_future_flows),
                              'simple_payback_month': s.simple_payback_month,
                              'discounted_payback_month': s.discounted_payback_month} for s in plan.scenarios]}
    payload = json.dumps(summary, ensure_ascii=True, sort_keys=True, separators=(',', ':'))
    return payload, 'sha256:' + sha256(payload.encode()).hexdigest()
