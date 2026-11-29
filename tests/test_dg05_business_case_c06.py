import json, unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal as D, localcontext
from hashlib import sha256
from orkio_v2.business_finance.business_case import (build_case, export_case, inspect_prd, ProductSpec, TaskTransitionAcceptance)
from orkio_v2.business_finance.engine import CTX
from orkio_v2.business_finance.delivery import Requirement, ReportedActual
from test_dg05_planning_c04 import BRIEF, DAY, inputs
from test_dg05_delivery_c05 import REF, END, REPORT

REQ=(Requirement('TASK-01','Member creates a task',('Valid task can be created',)),
     Requirement('TASK-02','Member advances a task',('todo to doing, doing to done, done stays done',)))
SPEC=ProductSpec('Manage team tasks',('member','manager'),REQ,('Tenant isolation required','Audit trail required'),('Payments','External network'),TaskTransitionAcceptance('TASK-02',(('todo','doing'),('doing','done'),('done','done'))))
OBS=ReportedActual(1,END,'BRL',D('900'),D('300'),D('9900'),REF)

def canonical(x):return json.dumps(x,ensure_ascii=True,sort_keys=True,separators=(',',':'))
def pin(x):return sha256(x.encode()).hexdigest()

class BusinessCaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case=build_case(BRIEF,inputs(),DAY,SPEC,(OBS,),REPORT,'SYNTHETIC_FIXTURE')
        cls.out=export_case(cls.case); cls.doc=json.loads(cls.out.business_case_json)
    def test_case_and_prd_pins_repeatable(self):
        self.assertEqual(self.out,export_case(self.case))
        self.assertEqual(self.out.business_case_sha256,pin(self.out.business_case_json))
        self.assertEqual(self.out.prd_sha256,pin(self.out.prd_json))
        self.assertEqual(inspect_prd(self.out.prd_json,self.out.prd_sha256,self.out.business_case_sha256),SPEC)
    def test_full_financial_reconciliation(self):
        with localcontext(CTX):
            self.assertEqual(sum(len(s.ledger) for s in self.case.plan.scenarios),180)
            for s in self.case.plan.scenarios:
                for row in s.ledger:
                    self.assertEqual(row.assets,row.liabilities+row.equity)
                    self.assertEqual(row.closing_cash,row.opening_cash+row.operating_cash_flow+row.investing_cash_flow+row.financing_cash_flow)
                self.assertEqual(s.projection.project_npv,s.dcf_future_flows+s.valuation.project_cashflows[0])
                self.assertEqual(s.projection.monthly_irr,D('.1'))
                self.assertEqual(s.simple_payback_month,2)
                self.assertEqual(s.discounted_payback_month,2)
    def test_reported_separate_all_scenarios(self):
        self.assertEqual(self.doc['observation_class'],'SYNTHETIC_FIXTURE')
        self.assertEqual(self.doc['observation_status'],'REPORTED_NOT_VERIFIED')
        self.assertEqual(self.doc['data_status'],'PROJECTED_NOT_ACTUAL')
        for entry,s in zip(self.doc['comparisons'],self.case.plan.scenarios):
            report=entry['report']; self.assertEqual(pin(canonical(report)),entry['sha256'])
            self.assertEqual(report['scenario'],s.projection.scenario)
            self.assertEqual(report['missing_months'],list(range(2,61)))
            for k in ('revenue','net_income','closing_cash'):
                m=report['rows'][0]['metrics'][k]
                self.assertEqual(D(m['variance_reported_minus_plan']),getattr(OBS,k)-getattr(s.ledger[0],k))
    def test_missing_actual_not_zero(self):
        out=export_case(replace(self.case,observations=()))
        d=json.loads(out.business_case_json);self.assertEqual(d['observation_status'],'NO_OBSERVATIONS')
        for v in d['comparisons']:self.assertEqual(v['report']['missing_months'],list(range(1,61)));self.assertEqual(v['report']['rows'],[])
    def test_invalid_actual_and_evidence(self):
        for ob in ((OBS,OBS),(replace(OBS,currency='USD'),),(replace(OBS,evidence=replace(REF,evidence_id='fixture-1')),)):
            with self.subTest(ob=ob),self.assertRaises(ValueError):export_case(replace(self.case,observations=ob))
        x=inputs();a=replace(x[0].assumptions,evidence=(replace(x[0].assumptions.evidence[0],source='conflicting source'),))
        with self.assertRaises(ValueError):build_case(BRIEF,(replace(x[0],assumptions=a),*x[1:]),DAY,SPEC,(),REPORT,'SYNTHETIC_FIXTURE')
    def test_no_fabricated_approval_or_actual(self):
        for kw in ({'execution_authorized':True},{'financial_execution_authorized':True},{'status':'APPROVED'},{'observation_class':'VERIFIED_ACTUAL'}):
            with self.subTest(kw=kw),self.assertRaises(ValueError):export_case(replace(self.case,**kw))
    def test_tampered_plan_rejected(self):
        p=self.case.plan;s=p.scenarios[0];r=s.ledger[0]
        s=replace(s,ledger=(replace(r,closing_cash=r.closing_cash+D(10),equity=r.equity+D(10)),*s.ledger[1:]))
        with self.assertRaises(ValueError):export_case(replace(self.case,plan=replace(p,scenarios=(s,*p.scenarios[1:]))))
    def test_minimized_prd(self):
        doc=json.loads(self.out.prd_json)
        self.assertEqual(doc['business_case_sha256'],self.out.business_case_sha256)
        self.assertEqual(doc['plan_sha256'],self.doc['plan_sha256'])
        self.assertNotIn('plan',doc);self.assertNotIn('comparisons',doc);self.assertNotIn('evidence_index',doc)
        self.assertFalse(doc['execution_authorized']);self.assertFalse(doc['financial_execution_authorized'])
    def test_prd_invalid_pins(self):
        for a,b in (('0'*64,self.out.business_case_sha256),(self.out.prd_sha256,'0'*64)):
            with self.assertRaises(ValueError):inspect_prd(self.out.prd_json,a,b)
    def test_prd_rejects_rehashed_spoof(self):
        for key,val in (('execution_authorized',True),('financial_execution_authorized',True),('approval','grant'),('status','APPROVED'),('environment','PRODUCTION')):
            doc=json.loads(self.out.prd_json);doc[key]=val;payload=canonical(doc)
            with self.subTest(key=key),self.assertRaises(ValueError):inspect_prd(payload,pin(payload),self.out.business_case_sha256)
    def test_prd_rejects_noncanonical_and_malformed(self):
        p=' '+self.out.prd_json
        with self.assertRaises(ValueError):inspect_prd(p,pin(p),self.out.business_case_sha256)
        doc=json.loads(self.out.prd_json);doc['product']['requirements'][0]['acceptance']='not-array';p=canonical(doc)
        with self.assertRaises(ValueError):inspect_prd(p,pin(p),self.out.business_case_sha256)
    def test_requirements_trace(self):
        for kw in ({'requirements':(REQ[0],REQ[0])},{'task_transition':replace(SPEC.task_transition,requirement_id='unknown')},{'actors':('member','member')}):
            with self.assertRaises(ValueError):replace(SPEC,**kw)
    def test_consumer_existing_dg03_sql_fixture(self):
        from tools.efata_dg03_lab.factory import generate,evaluate
        spec=inspect_prd(self.out.prd_json,self.out.prd_sha256,self.out.business_case_sha256)
        results=evaluate(generate(dict(spec.task_transition.transitions)))
        self.assertEqual(len(results),4);self.assertTrue(all(r['actual']==r['expected'] for r in results))
    def test_consumer_wrong_transition_detected(self):
        from tools.efata_dg03_lab.factory import generate,evaluate
        bad=replace(SPEC,task_transition=replace(SPEC.task_transition,transitions=(('todo','done'),('doing','done'),('done','done'))))
        out=export_case(replace(self.case,spec=bad))
        spec=inspect_prd(out.prd_json,out.prd_sha256,out.business_case_sha256)
        results=evaluate(generate(dict(spec.task_transition.transitions)))
        self.assertTrue(any(r['actual']!=r['expected'] for r in results))

    def test_explicit_statement_views(self):
        for s,view in zip(self.case.plan.scenarios,self.doc['financial_statements']):
            self.assertEqual(len(view['months']),60)
            for row,m in zip(s.ledger,view['months']):
                self.assertEqual(D(m['dre']['net_income']),row.net_income)
                self.assertEqual(D(m['bp']['projected_assets']),row.assets)
                self.assertEqual(D(m['bp']['balance_difference']),D(0))
                self.assertEqual(D(m['fc']['cash_difference']),D(0))
                self.assertEqual(D(m['fc']['closing_cash']),row.closing_cash)
    def test_signed_deficit_not_statutory_cash(self):
        x=inputs();a=x[0].assumptions;a=replace(a,base=replace(a.base,opening_equity=D(0),fixed_cost=D('10000')))
        c=build_case(BRIEF,(replace(x[0],assumptions=a),*x[1:]),DAY,SPEC,(),REPORT,'SYNTHETIC_FIXTURE')
        bp=json.loads(export_case(c).business_case_json)['financial_statements'][0]['months'][0]['bp']
        self.assertLess(D(bp['signed_net_cash']),D(0))
        self.assertEqual(bp['balance_status'],'SIGNED_DEFICIT_DIAGNOSTIC_NOT_STATUTORY')
        self.assertGreater(D(bp['funding_gap']),D(0))
