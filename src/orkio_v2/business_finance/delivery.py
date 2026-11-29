"""EFATA-DG05 R05. Pure laboratory exports, no IAM, persistence or execution."""
from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from hashlib import sha256
import json
from .advanced import EvidenceReference
from .engine import CTX, money, validate, D, ZERO
from .planning import PortfolioPlan, export_plan, _wire

VERSION = 'BusinessPlan/FinancialEvidence.v1-proposed'
METRICS = ('revenue', 'net_income', 'closing_cash')


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'))


def _hash(payload):
    return sha256(payload.encode('utf-8')).hexdigest()


def _text(s, limit=1000):
    if type(s) is not str or not s.strip() or len(s)>limit:
        raise ValueError('invalid text')


def _period(as_of, month):
    # Explicit convention: month 1 is first complete calendar month after plan date.
    offset = as_of.year*12+as_of.month-1+month
    year, m = divmod(offset, 12)
    return date(year,m+1,monthrange(year,m+1)[1])


@dataclass(frozen=True)
class ReportedActual:
    month: int
    period_end: date
    currency: str
    revenue: Decimal
    net_income: Decimal
    closing_cash: Decimal
    evidence: EvidenceReference

    def __post_init__(self):
        if type(self.month) is not int or not 1<=self.month<=60 or type(self.period_end) is not date:
            raise ValueError('invalid period')
        if self.currency not in ('BRL','USD','EUR') or type(self.evidence) is not EvidenceReference or self.evidence.kind!='OBSERVATION':
            raise ValueError('observation reference required')
        if self.evidence.as_of<self.period_end:
            raise ValueError('observation predates close')
        with localcontext(CTX):
            for key in METRICS:
                val=getattr(self,key)
                if type(val) is not Decimal:
                    raise ValueError('Decimal required')
                validate(val, ZERO if key=='revenue' else D('-1000000000000'))
                if val!=money(val):
                    raise ValueError('actual requires cents')


@dataclass(frozen=True)
class Requirement:
    requirement_id: str
    user_story: str
    acceptance: tuple[str,...]

    def __post_init__(self):
        _text(self.requirement_id,80); _text(self.user_story)
        if type(self.acceptance) is not tuple or not 1<=len(self.acceptance)<=20:
            raise ValueError('acceptance criteria required')
        for x in self.acceptance: _text(x)


def _check_plan(plan, expected_sha256):
    payload, receipt=export_plan(plan)  # recalculates and rejects manipulated rows/indicators
    if type(expected_sha256) is not str or receipt!=expected_sha256:
        raise ValueError('plan pin mismatch')
    return payload,receipt


def compare_reported(plan: PortfolioPlan, expected_plan_sha256: str, scenario: str,
                     observations: tuple[ReportedActual,...], report_as_of: date):
    """No forecast overwrite; declared observations are not verified actuals."""
    _,receipt=_check_plan(plan,expected_plan_sha256)
    if type(report_as_of) is not date or report_as_of<plan.as_of or type(observations) is not tuple or len(observations)>60:
        raise ValueError('invalid report')
    s=next((s for s in plan.scenarios if s.projection.scenario==scenario),None)
    if s is None: raise ValueError('unknown scenario')
    if any(type(a) is not ReportedActual for a in observations): raise ValueError('invalid observation')
    if len({a.month for a in observations})!=len(observations): raise ValueError('duplicate period')
    # The same reference ID cannot mean different metadata within this report.
    refs={}
    rows=[]
    with localcontext(CTX):
        for a in sorted(observations,key=lambda x:x.month):
            if a.currency!=s.projection.currency or a.period_end!=_period(plan.as_of,a.month) or a.evidence.as_of>report_as_of:
                raise ValueError('currency/period/evidence date mismatch')
            ref=a.evidence
            if ref.evidence_id in refs and refs[ref.evidence_id]!=ref:
                raise ValueError('conflicting evidence reference')
            refs[ref.evidence_id]=ref
            projected=s.ledger[a.month-1]
            metrics={}
            for k in METRICS:
                p=getattr(projected,k); observed=getattr(a,k)
                metrics[k]={'projected':_wire(p),'reported':_wire(observed),'variance_reported_minus_plan':_wire(observed-p)}
            rows.append({'month':a.month,'period_end':a.period_end.isoformat(),'metrics':metrics,'evidence':_wire(ref)})
    payload={'version':VERSION,'plan_sha256':receipt,'scenario':scenario,'currency':s.projection.currency,
             'report_as_of':report_as_of.isoformat(),'period_convention':'FIRST_FULL_MONTH_AFTER_PLAN_DATE',
             'data_status':'REPORTED_NOT_VERIFIED' if rows else 'NO_OBSERVATIONS',
             'coverage_months':len(rows),'missing_months':[i for i in range(1,61) if i not in {a.month for a in observations}],
             'rows':rows,'financial_execution_authorized':False,'review':'HUMAN_REVIEW_REQUIRED'}
    data=_json(payload);return data,_hash(data)


def export_delivery(plan: PortfolioPlan, expected_plan_sha256: str, requirements: tuple[Requirement,...]):
    """Versioned proposal for DG03. Contains no executable capability or approval."""
    full,receipt=_check_plan(plan,expected_plan_sha256)
    if type(requirements) is not tuple or not 1<=len(requirements)<=50 or any(type(r) is not Requirement for r in requirements):
        raise ValueError('typed requirements required')
    if len({r.requirement_id for r in requirements})!=len(requirements):raise ValueError('duplicate requirement')
    brief={'version':'dg05.dg03-business-brief.v1-proposed','plan_sha256':receipt,'brief':_wire(plan.brief),
           'requirements':_wire(requirements),'market_status':plan.market_status,'data_status':plan.data_status,
           'currency':plan.scenarios[0].projection.currency,'horizon_months':60,
           'scenarios':[{'name':s.projection.scenario,'funding_gap':_wire(s.projection.peak_funding_gap),
                         'feasibility':s.feasibility,'assumptions_sha256':s.projection.assumptions_sha256} for s in plan.scenarios],
           'status':'DRAFT_HUMAN_REVIEW_REQUIRED','execution_authorized':False,'financial_execution_authorized':False}
    handoff=_json(brief)
    return {'version':VERSION,'plan_json':full,'plan_sha256':receipt,'dg03_brief_json':handoff,'dg03_brief_sha256':_hash(handoff)}
