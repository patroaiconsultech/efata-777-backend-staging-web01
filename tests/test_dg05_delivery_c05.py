import json, unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal as D, localcontext
from hashlib import sha256
from orkio_v2.business_finance.engine import CTX
from orkio_v2.business_finance.advanced import EvidenceReference
from orkio_v2.business_finance.planning import build_plan, export_plan
from orkio_v2.business_finance.delivery import ReportedActual, Requirement, compare_reported, export_delivery
from test_dg05_planning_c04 import BRIEF, DAY, inputs

END=date(2026,12,31); REPORT=date(2027,1,5)
REF=EvidenceReference('actual-1','synthetic observation',REPORT,'BR','test-only','LOW','OBSERVATION')
REQ=(Requirement('TASK-01','As a member I want to create a task',('A valid task can be created','No cross-tenant visibility')),)

class DeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p=build_plan(BRIEF,inputs(),DAY);cls.payload,cls.pin=export_plan(cls.p)
        cls.actual=ReportedActual(1,END,'BRL',D('900'),D('300'),D('9900'),REF)
    def compare(self,rows=None,**kw):
        return compare_reported(self.p,kw.get('pin',self.pin),kw.get('scenario','base'),(self.actual,) if rows is None else rows,kw.get('day',REPORT))
    def test_variance_and_no_overwrite(self):
        out,h=self.compare();r=json.loads(out);m=r['rows'][0]['metrics'];p=self.p.scenarios[1].ledger[0]
        for name in ('revenue','net_income','closing_cash'):
            self.assertEqual(D(m[name]['variance_reported_minus_plan']),getattr(self.actual,name)-getattr(p,name))
        self.assertEqual(r['data_status'],'REPORTED_NOT_VERIFIED'); self.assertFalse(r['financial_execution_authorized'])
        self.assertEqual(export_plan(self.p),(self.payload,self.pin));self.assertEqual(h,sha256(out.encode()).hexdigest())
    def test_no_observations_not_zero(self):
        r=json.loads(self.compare(())[0]);self.assertEqual(r['data_status'],'NO_OBSERVATIONS');self.assertEqual(r['missing_months'],list(range(1,61)))
    def test_invalid_actual(self):
        for kw in ({'revenue':D('NaN')},{'net_income':D('Infinity')},{'revenue':D('-1')},{'closing_cash':D('1.001')},{'revenue':1},{'month':True},{'evidence':replace(REF,kind='ASSUMPTION')}):
            with self.subTest(kw=kw),self.assertRaises(ValueError):replace(self.actual,**kw)
    def test_negative_actual_permitted(self):
        self.assertEqual(replace(self.actual,net_income=D(-1),closing_cash=D(-2)).closing_cash,D(-2))
    def test_duplicate_month(self):
        with self.assertRaises(ValueError):self.compare((self.actual,self.actual))
    def test_bad_currency_period_future(self):
        for a in (replace(self.actual,currency='USD'),replace(self.actual,period_end=date(2026,12,30)),replace(self.actual,evidence=replace(REF,as_of=date(2027,1,6)))):
            with self.assertRaises(ValueError):self.compare((a,))
    def test_pin_and_scenario_rejected(self):
        for kw in ({'pin':'0'*64},{'scenario':'unknown'},{'day':DAY}):
            with self.assertRaises(ValueError):self.compare(**kw)
    def test_report_order_deterministic(self):
        ref=replace(REF,as_of=date(2027,2,2));a=replace(self.actual,month=2,period_end=date(2027,1,31),evidence=replace(ref,evidence_id='actual-2'))
        self.assertEqual(self.compare((self.actual,a),day=ref.as_of),self.compare((a,self.actual),day=ref.as_of))
    def test_reference_id_conflict(self):
        a=replace(self.actual,month=2,period_end=date(2027,1,31),evidence=replace(REF,as_of=date(2027,2,2)))
        with self.assertRaises(ValueError):self.compare((self.actual,a),day=a.evidence.as_of)
    def test_dg03_contract(self):
        e=export_delivery(self.p,self.pin,REQ); b=json.loads(e['dg03_brief_json'])
        self.assertEqual(b['plan_sha256'],self.pin);self.assertEqual(b['requirements'][0]['requirement_id'],'TASK-01')
        self.assertEqual(b['horizon_months'],60);self.assertEqual(len(b['scenarios']),3)
        self.assertFalse(b['execution_authorized']);self.assertFalse(b['financial_execution_authorized'])
        self.assertEqual(e['plan_json'],self.payload);self.assertEqual(e['dg03_brief_sha256'],sha256(e['dg03_brief_json'].encode()).hexdigest())
        self.assertEqual(e,export_delivery(self.p,self.pin,REQ))
    def test_dg03_invalid_requirements_and_tamper(self):
        for req in ((),(REQ[0],REQ[0]),({'requirement_id':'x'},)):
            with self.assertRaises(ValueError):export_delivery(self.p,self.pin,req)
        with self.assertRaises(ValueError):export_delivery(replace(self.p,financial_execution_authorized=True),self.pin,REQ)
    def test_all_statements_and_indicators(self):
        w=json.loads(export_delivery(self.p,self.pin,REQ)['plan_json'])
        with localcontext(CTX):
            for s,model in zip(w['scenarios'],self.p.scenarios):
                self.assertEqual(len(s['ledger']),60)
                for r in model.ledger:
                    self.assertEqual(r.assets,r.liabilities+r.equity)
                    self.assertEqual(r.closing_cash,r.opening_cash+r.operating_cash_flow+r.investing_cash_flow+r.financing_cash_flow)
                self.assertEqual(model.projection.project_npv,model.dcf_future_flows+model.valuation.project_cashflows[0])
                self.assertEqual(model.projection.monthly_irr,D('.1'))
                self.assertEqual(model.simple_payback_month,2)
