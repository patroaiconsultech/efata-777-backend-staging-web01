"""EFATA-DG05 R06: unified BusinessCase.v1/PRD producer and pure consumer port.
No IAM, persistence, remote IO, spending or execution grants. Proposed G1 only.
"""
from dataclasses import dataclass
from datetime import date
from decimal import localcontext
from hashlib import sha256
import json
import re

from .qualification import BusinessBrief
from .planning import PortfolioPlan, ScenarioInput, build_plan, export_plan, _wire
from .delivery import ReportedActual, Requirement, compare_reported, _text, _period
from .engine import CTX, ZERO

CASE_VERSION = 'BusinessCase.v1'
PRD_VERSION = 'ProductRequirements.v1'
REVIEW = 'DRAFT_HUMAN_REVIEW_REQUIRED'
STATES = ('todo', 'doing', 'done')
MAX_PRD_BYTES = 256_000


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _digest(payload):
    return sha256(payload.encode('utf-8')).hexdigest()


def _pin(value):
    if type(value) is not str or re.fullmatch('[0-9a-f]{64}', value) is None:
        raise ValueError('SHA256 pin required')


def _texts(values, minimum=1, maximum=30):
    if type(values) is not tuple or not minimum <= len(values) <= maximum:
        raise ValueError('invalid text list')
    for s in values:
        _text(s)
    if len(set(values)) != len(values):
        raise ValueError('duplicate text')


@dataclass(frozen=True)
class TaskTransitionAcceptance:
    """Explicit, machine-readable subset supported by the existing DG03 SQL fixture."""
    requirement_id: str
    transitions: tuple[tuple[str, str], ...]

    def __post_init__(self):
        _text(self.requirement_id, 80)
        if type(self.transitions) is not tuple or len(self.transitions) != len(STATES):
            raise ValueError('three transitions required')
        if any(type(t) is not tuple or len(t) != 2 or any(type(v) is not str or v not in STATES for v in t) for t in self.transitions):
            raise ValueError('unsupported transition')
        if tuple(k for k, _ in self.transitions) != STATES:
            raise ValueError('unique canonical source states required')


@dataclass(frozen=True)
class ProductSpec:
    goal: str
    actors: tuple[str, ...]
    requirements: tuple[Requirement, ...]
    nonfunctional: tuple[str, ...]
    out_of_scope: tuple[str, ...]
    task_transition: TaskTransitionAcceptance | None = None

    def __post_init__(self):
        _text(self.goal)
        _texts(self.actors); _texts(self.nonfunctional); _texts(self.out_of_scope)
        if type(self.requirements) is not tuple or not 1 <= len(self.requirements) <= 50 or any(type(r) is not Requirement for r in self.requirements):
            raise ValueError('typed requirements required')
        ids = {r.requirement_id for r in self.requirements}
        if len(ids) != len(self.requirements):
            raise ValueError('duplicate requirement')
        if self.task_transition is not None and (type(self.task_transition) is not TaskTransitionAcceptance or self.task_transition.requirement_id not in ids):
            raise ValueError('machine acceptance must trace to requirement')


@dataclass(frozen=True)
class BusinessCase:
    plan: PortfolioPlan
    spec: ProductSpec
    observations: tuple[ReportedActual, ...]
    report_as_of: date
    observation_class: str
    version: str = CASE_VERSION
    status: str = REVIEW
    execution_authorized: bool = False
    financial_execution_authorized: bool = False


@dataclass(frozen=True)
class CaseArtifacts:
    business_case_json: str
    business_case_sha256: str
    prd_json: str
    prd_sha256: str


def build_case(brief: BusinessBrief, scenarios: tuple[ScenarioInput, ...], as_of: date,
               spec: ProductSpec, observations: tuple[ReportedActual, ...], report_as_of: date,
               observation_class: str) -> BusinessCase:
    if type(spec) is not ProductSpec or type(observations) is not tuple or len(observations) > 60 or any(type(a) is not ReportedActual for a in observations):
        raise ValueError('invalid product or observations')
    if observation_class not in ('SYNTHETIC_FIXTURE', 'DECLARED_OBSERVATION'):
        raise ValueError('verified actual status is not available')
    case = BusinessCase(build_plan(brief, scenarios, as_of), spec,
                        tuple(sorted(observations, key=lambda a: a.month)), report_as_of, observation_class)
    export_case(case)  # validate at producer boundary
    return case


def _statements(plan):
    """Explicit views derived only from qualified ledger; signed deficits are diagnostic."""
    scenarios=[]
    with localcontext(CTX):
        for s in plan.scenarios:
            months=[]
            for r in s.ledger:
                dre={k:_wire(getattr(r,k)) for k in ('revenue','variable_cost','fixed_cost','ebitda','depreciation','interest','profit_tax','net_income')}
                bp={k:_wire(getattr(r,k)) for k in ('receivables','fixed_assets','payables','debt','equity','funding_gap')}
                bp.update(signed_net_cash=_wire(r.closing_cash), projected_assets=_wire(r.assets), projected_liabilities=_wire(r.liabilities),
                          liabilities_plus_equity=_wire(r.liabilities+r.equity),
                          balance_difference=_wire(r.assets-r.liabilities-r.equity),
                          balance_status='SIGNED_DEFICIT_DIAGNOSTIC_NOT_STATUTORY' if r.closing_cash<ZERO else 'PROJECTED_NOT_STATUTORY')
                fc={k:_wire(getattr(r,k)) for k in ('opening_cash','receipts','operating_payments','operating_cash_flow','investing_cash_flow','financing_cash_flow','closing_cash','debt_draw','principal_payment','equity_injection')}
                fc['cash_difference']=_wire(r.closing_cash-r.opening_cash-r.operating_cash_flow-r.investing_cash_flow-r.financing_cash_flow)
                months.append({'month':r.month,'period_end':_period(plan.as_of,r.month).isoformat(),'dre':dre,'bp':bp,'fc':fc})
            scenarios.append({'scenario':s.projection.scenario,'currency':s.projection.currency,'data_status':'PROJECTED_NOT_ACTUAL','months':months})
    return scenarios


def export_case(case: BusinessCase) -> CaseArtifacts:
    if (type(case) is not BusinessCase or type(case.plan) is not PortfolioPlan or type(case.spec) is not ProductSpec
        or case.version != CASE_VERSION or case.status != REVIEW or case.execution_authorized is not False
        or case.financial_execution_authorized is not False or case.observation_class not in ('SYNTHETIC_FIXTURE','DECLARED_OBSERVATION')):
        raise ValueError('invalid case or unauthorized state')
    if type(case.observations) is not tuple or len(case.observations) > 60 or any(type(a) is not ReportedActual for a in case.observations):
        raise ValueError('invalid observations')
    if tuple(sorted(case.observations, key=lambda a:a.month)) != case.observations:
        raise ValueError('noncanonical observation order')
    plan_payload, plan_pin = export_plan(case.plan)  # recalculate ledger and all indicators
    refs = {}
    def register(ref):
        if ref.evidence_id in refs and refs[ref.evidence_id] != ref:
            raise ValueError('conflicting case-wide evidence ID')
        refs[ref.evidence_id] = ref
    for s in case.plan.scenarios:
        for ref in s.assumptions.evidence:
            register(ref)
    for obs in case.observations:
        register(obs.evidence)
    reports = []
    for s in case.plan.scenarios:
        payload, pin = compare_reported(case.plan, plan_pin, s.projection.scenario, case.observations, case.report_as_of)
        reports.append({'report':json.loads(payload), 'sha256':pin})
    product = _wire(case.spec)
    # Structured financial evidence stays in the case; caller must review free-text requirements.
    document = {'schema':CASE_VERSION, 'schema_status':'PROPOSED', 'status':REVIEW,
                'environment':'LAB_ONLY', 'data_status':'PROJECTED_NOT_ACTUAL',
                'observation_class':case.observation_class, 'observation_status':'REPORTED_NOT_VERIFIED' if case.observations else 'NO_OBSERVATIONS',
                'report_as_of':case.report_as_of.isoformat(), 'plan_sha256':plan_pin,
                'plan':json.loads(plan_payload), 'financial_statements':_statements(case.plan), 'comparisons':reports,
                'evidence_index':[_wire(refs[k]) for k in sorted(refs)], 'product':product,
                'execution_authorized':False, 'financial_execution_authorized':False}
    case_payload = _canonical(document); case_pin = _digest(case_payload)
    # Deliberately omit accounting rows, source metadata and monetary values from PRD.
    prd = {'schema':PRD_VERSION, 'schema_status':'PROPOSED', 'status':REVIEW,
           'environment':'LAB_ONLY', 'business_case_sha256':case_pin, 'plan_sha256':plan_pin,
           'product':product, 'execution_authorized':False, 'financial_execution_authorized':False}
    prd_payload = _canonical(prd)
    if len(prd_payload.encode()) > MAX_PRD_BYTES:
        raise ValueError('PRD exceeds consumer limit')
    return CaseArtifacts(case_payload, case_pin, prd_payload, _digest(prd_payload))


def inspect_prd(payload: str, expected_prd_sha256: str, expected_case_sha256: str) -> ProductSpec:
    """Read-only port: pins supplied by trusted caller; digest is not authorization.
    Reject unknown keys, noncanonical bytes, invalid requirements and approval claims.
    """
    _pin(expected_prd_sha256); _pin(expected_case_sha256)
    if type(payload) is not str or len(payload) > MAX_PRD_BYTES or len(payload.encode()) > MAX_PRD_BYTES or _digest(payload) != expected_prd_sha256:
        raise ValueError('PRD pin/size mismatch')
    try:
        doc = json.loads(payload)
        keys = {'schema','schema_status','status','environment','business_case_sha256','plan_sha256','product','execution_authorized','financial_execution_authorized'}
        if type(doc) is not dict or set(doc) != keys or _canonical(doc) != payload:
            raise ValueError('noncanonical or unknown PRD fields')
        if (doc['schema'] != PRD_VERSION or doc['schema_status'] != 'PROPOSED' or doc['status'] != REVIEW
            or doc['environment'] != 'LAB_ONLY' or doc['business_case_sha256'] != expected_case_sha256
            or doc['execution_authorized'] is not False or doc['financial_execution_authorized'] is not False):
            raise ValueError('invalid PRD scope or approval')
        _pin(doc['plan_sha256'])
        p = doc['product']
        if type(p) is not dict or set(p) != {'goal','actors','requirements','nonfunctional','out_of_scope','task_transition'}:
            raise ValueError('invalid product fields')
        for k in ('actors','requirements','nonfunctional','out_of_scope'):
            if type(p[k]) is not list: raise ValueError('array required')
        requirements=[]
        for r in p['requirements']:
            if type(r) is not dict or set(r) != {'requirement_id','user_story','acceptance'} or type(r['acceptance']) is not list:
                raise ValueError('invalid requirement fields')
            requirements.append(Requirement(r['requirement_id'],r['user_story'],tuple(r['acceptance'])))
        t=p['task_transition']; acceptance=None
        if t is not None:
            if type(t) is not dict or set(t) != {'requirement_id','transitions'} or type(t['transitions']) is not list or any(type(v) is not list for v in t['transitions']):
                raise ValueError('invalid machine acceptance')
            acceptance=TaskTransitionAcceptance(t['requirement_id'],tuple(tuple(v) for v in t['transitions']))
        spec=ProductSpec(p['goal'],tuple(p['actors']),tuple(requirements),tuple(p['nonfunctional']),tuple(p['out_of_scope']),acceptance)
        if _wire(spec) != p: raise ValueError('wire mismatch')
        return spec
    except (TypeError, KeyError, RecursionError, UnicodeError, OverflowError) as exc:
        raise ValueError('invalid PRD') from exc
