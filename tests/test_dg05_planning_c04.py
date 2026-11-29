import unittest, json
from dataclasses import replace
from datetime import date
from decimal import Decimal as D, localcontext
from hashlib import sha256
from orkio_v2.business_finance.engine import AssumptionSet, CTX
from orkio_v2.business_finance.advanced import AdvancedAssumptions, EvidenceReference, required_fields
from orkio_v2.business_finance.qualification import BusinessBrief, ValuationInputs
from orkio_v2.business_finance.planning import build_plan, export_plan, mission_contribution, ScenarioInput
from orkio_v2.runtime.contracts import CanonicalTurnContext, RuntimeChannel, RuntimeRouteFamily
from orkio_v2.runtime.mission_lab import Approval, Mission, Task, delegate

DAY=date(2026,11,27)
BRIEF=BusinessBrief('Task manager demo','Organizar tarefas','PME','BR',('synthetic lab only',))

def inputs():
    z=(D(0),)*60
    evidence=EvidenceReference('fixture-1','synthetic test',DAY,'BR','test-only','LOW','ASSUMPTION')
    result=[]
    for name, price in [('pessimistic','40'),('base','100'),('optimistic','150')]:
        base=AssumptionSet('BRL',60,D('10000'),D(0),D(10),D('.05'),D(price),D(20),D(300),D(100),D(10),D('.2'),D('.01'),D(0))
        a=AdvancedAssumptions(base,1,1,D('.01'),z,z,z,(evidence,),tuple((k,'fixture-1') for k in sorted(required_fields())))
        v=ValuationInputs('BRL',D('.01'),(D(-100),D(0),D(121))+z[:58],'explicit project cash flows; no terminal','fixture-1')
        result.append(ScenarioInput(name,a,v,'fixture-1'))
    return tuple(result)

class PlanTests(unittest.TestCase):
    def test_180_months_and_cash(self):
        p=build_plan(BRIEF,inputs(),DAY)
        self.assertEqual(sum(len(s.ledger) for s in p.scenarios),180)
        with localcontext(CTX):
            for s in p.scenarios:
                for r in s.ledger:
                    self.assertEqual(r.assets,r.liabilities+r.equity)
                    self.assertEqual(r.closing_cash,r.opening_cash+r.operating_cash_flow+r.investing_cash_flow+r.financing_cash_flow)
        self.assertLess(p.scenarios[0].projection.total_revenue,p.scenarios[1].projection.total_revenue)
        self.assertLess(p.scenarios[1].projection.total_revenue,p.scenarios[2].projection.total_revenue)
    def test_metrics(self):
        s=build_plan(BRIEF,inputs(),DAY).scenarios[1]
        self.assertEqual(s.projection.monthly_irr,D('.1'))
        self.assertEqual(s.simple_payback_month,2);self.assertEqual(s.discounted_payback_month,2)
        self.assertAlmostEqual(s.dcf_future_flows,D(121)/D('1.0201'),places=20)
        self.assertAlmostEqual(s.projection.project_npv,s.dcf_future_flows-D(100),places=20)
    def test_no_payback_and_ambiguous_irr(self):
        x=inputs();v=replace(x[0].valuation,project_cashflows=(D(-100),D(110),D(-20))+(D(0),)*58)
        s=build_plan(BRIEF,(replace(x[0],valuation=v),*x[1:]),DAY).scenarios[0]
        self.assertIsNone(s.simple_payback_month);self.assertIsNone(s.discounted_payback_month);self.assertIsNone(s.projection.monthly_irr)
    def test_invalid_scenarios(self):
        x=inputs()
        for invalid in (x[:2],(x[0],x[0],x[2]),list(x), (replace(x[0],scenario='fake'),*x[1:])):
            with self.assertRaises(ValueError):build_plan(BRIEF,invalid,DAY)
    def test_mixed_currency_and_discount(self):
        x=inputs()
        for item in (replace(x[0],valuation=replace(x[0].valuation,currency='USD')),replace(x[0],valuation=replace(x[0].valuation,monthly_discount=D('.02')))):
            with self.assertRaises(ValueError):build_plan(BRIEF,(item,*x[1:]),DAY)
    def test_missing_and_future_evidence(self):
        x=inputs()
        for item,day in ((replace(x[0],valuation_evidence_id='bad'),DAY),(x[0],date(2026,11,26))):
            with self.assertRaises(ValueError):build_plan(BRIEF,(item,*x[1:]),day)
        p=build_plan(BRIEF,(replace(x[0],assumptions=replace(x[0].assumptions,bindings=())),*x[1:]),DAY)
        self.assertEqual(p.scenarios[0].projection.evidence_status,'INSUFFICIENT_EVIDENCE')
    def test_wire_and_tamper(self):
        p=build_plan(BRIEF,inputs(),DAY);a,h=export_plan(p);b,k=export_plan(p)
        self.assertEqual((a,h),(b,k));self.assertEqual(h,sha256(a.encode()).hexdigest())
        w=json.loads(a);self.assertFalse(w['financial_execution_authorized']);self.assertEqual(w['data_status'],'PROJECTED_NOT_ACTUAL')
        self.assertIsInstance(w['scenarios'][0]['ledger'][0]['revenue'],str)
        for bad in (replace(p,financial_execution_authorized=True),replace(p,scenarios=(replace(p.scenarios[0],dcf_future_flows=D(999)),*p.scenarios[1:]))):
            with self.assertRaises(ValueError):export_plan(bad)
    def test_consumer_real_lab_delegate(self):
        t=CanonicalTurnContext('exec','req','thread','tenant','user','team','chair','chair','chair','Chair',None,RuntimeRouteFamily.TEAM,RuntimeChannel.CHAT_JSON,True,'lab',False,False,True)
        m=Mission('m','tenant','user','thread','chair','exec','req');tasks=(Task('finance','dg05','plan'),Task('peer','peer','review'))
        grants=tuple(Approval(m,x,'fixture-'+x.task_id) for x in tasks)
        called=[]
        def handler():called.append(1);return mission_contribution(BRIEF,inputs(),DAY)
        registry={('dg05','plan'):handler,('peer','review'):lambda:('review required','fixture:peer')}
        with self.assertRaises(PermissionError):delegate(t,replace(m,tenant_id='other'),tasks,grants,registry)
        with self.assertRaises(PermissionError):delegate(t,m,tasks,grants[:1],registry)
        self.assertEqual(called,[])
        out=delegate(t,m,tasks,grants,registry);self.assertEqual(called,[1]);row=out.contributions[0]
        self.assertEqual(row.message.source_agent_id,'dg05');self.assertEqual(row.evidence[0],'sha256:'+sha256(row.message.content.encode()).hexdigest())
        summary=json.loads(row.message.content)
        self.assertFalse(summary['financial_execution_authorized']); self.assertFalse(summary['artifact_persisted'])
        self.assertEqual(summary['plan_sha256'],export_plan(build_plan(BRIEF,inputs(),DAY))[1])
        self.assertLess(len(row.message.content),10000)
    def test_horizon_rejected(self):
        x=inputs();a=x[0].assumptions;z=(D(0),)*12
        a=replace(a,base=replace(a.base,months=12),debt_draws=z,principal_payments=z,equity_injections=z)
        with self.assertRaises(ValueError):build_plan(BRIEF,(replace(x[0],assumptions=a),*x[1:]),DAY)
    def test_unfunded_no_implicit_approval(self):
        x=inputs();a=x[0].assumptions
        a=replace(a,base=replace(a.base,opening_equity=D(0),fixed_cost=D('10000')))
        p=build_plan(BRIEF,(replace(x[0],assumptions=a),*x[1:]),DAY)
        self.assertEqual(p.scenarios[0].feasibility,'UNFUNDED_SHORTFALL'); self.assertFalse(p.financial_execution_authorized)
        self.assertGreater(p.scenarios[0].projection.peak_funding_gap,D(0))

if __name__=='__main__':unittest.main()
