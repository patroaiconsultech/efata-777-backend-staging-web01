"""Synthetic adversarial financial qualification checks, no IO or real data."""
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal as D, localcontext
from orkio_v2.business_finance.advanced import project_advanced, EvidenceReference, required_fields
from orkio_v2.business_finance.qualification import BusinessBrief, ValuationInputs, qualify, verify_ledger, build_business_plan
from test_dg05_financial_engine_c02 import a

NOW = date(2026,11,27)
BRIEF = BusinessBrief('Synthetic business','Test plan','Synthetic segment','BR',('No financial execution',))

class QualificationTests(unittest.TestCase):
    def test_sixty_month_three_scenarios(self):
        for scenario,price in [('pessimistic','80'),('base','100'),('optimistic','120')]:
            v=a(); v=replace(v,base=replace(v.base,price=D(price)),debt_draws=(D('1000'),)+(D(0),)*59,principal_payments=(D(0),)+(D('100'),)*10+(D(0),)*49)
            run=project_advanced(scenario,v); p=qualify(v,run,NOW)
            self.assertEqual(p.months,60); self.assertEqual(len(p.model_sha256),64)
            self.assertFalse(p.financial_execution_authorized)
            self.assertEqual(p.evidence_status,'INSUFFICIENT_EVIDENCE')

    def test_reject_forged_rows(self):
        v=a(2); run=project_advanced('base',v); row=run.ledger[0]
        for k in ('revenue','receipts','net_income','closing_cash','debt','equity','working_capital','customers'):
            with self.subTest(k=k),self.assertRaises(ValueError):
                verify_ledger(v,replace(run,ledger=(replace(row,**{k:getattr(row,k)+D(1)}),run.ledger[1])))

    def test_balanced_but_forged_row(self):
        v=a(1); run=project_advanced('base',v); r=run.ledger[0]
        forged=replace(r,closing_cash=r.closing_cash+D(10),equity=r.equity+D(10),financing_cash_flow=r.financing_cash_flow+D(10),equity_injection=D(10))
        self.assertEqual(forged.assets,forged.liabilities+forged.equity)
        with self.assertRaises(ValueError): verify_ledger(v,replace(run,ledger=(forged,)))

    def test_bad_provenance_and_decisions(self):
        v=a(1); run=project_advanced('base',v)
        for kw in ({'assumptions_sha256':'x'},{'approval_status':'APPROVED'},{'evidence_status':'VERIFIED'},{'missing_evidence':()},{'liquidity_status':'UNFUNDED_SHORTFALL'},{'ledger':()},{'scenario':'unknown'},{'version':'fake'}):
            with self.subTest(kw=kw), self.assertRaises(ValueError): verify_ledger(v,replace(run,**kw))

    def test_nonfinite_and_invalid_type(self):
        v=a(1); run=project_advanced('base',v)
        for x in (D('NaN'),D('Infinity'),1.0,True):
            with self.subTest(x=x),self.assertRaises(ValueError): verify_ledger(v,replace(run,ledger=(replace(run.ledger[0],closing_cash=x),)))

    def test_future_source(self):
        v=replace(a(1),evidence=(EvidenceReference('future','fixture',date(2027,1,1),'BR','fixture','LOW','ASSUMPTION'),))
        with self.assertRaises(ValueError): qualify(v,project_advanced('base',v),NOW)

    def test_declared_not_verified(self):
        e=EvidenceReference('fixture','synthetic',NOW,'BR','fixture','LOW','ASSUMPTION')
        v=replace(a(1),evidence=(e,),bindings=tuple((k,'fixture') for k in sorted(required_fields())))
        self.assertEqual(qualify(v,project_advanced('base',v),NOW).evidence_status,'REFERENCES_DECLARED_NOT_VERIFIED')

    def test_known_npv_irr(self):
        v=a(2); val=ValuationInputs('BRL',D('.1'),(D('-100'),D('0'),D('121')),'synthetic project cashflows','fixture')
        p=qualify(v,project_advanced('base',v),NOW,val)
        self.assertEqual(p.project_npv,D(0)); self.assertEqual(p.monthly_irr,D('.1')); self.assertEqual(p.irr_status,'CONVENTIONAL_MONTHLY_IRR')

    def test_nonconventional_irr(self):
        v=a(2); val=ValuationInputs('BRL',D('.1'),(D('-100'),D('230'),D('-132')),'synthetic','fixture')
        p=qualify(v,project_advanced('base',v),NOW,val)
        self.assertIsNone(p.monthly_irr);self.assertEqual(p.irr_status,'UNDEFINED_OR_OUT_OF_RANGE')

    def test_reject_currency_horizon(self):
        v=a(2); run=project_advanced('base',v)
        for currency,flows in [('USD',('-100','0','121')),('BRL',('-100','110'))]:
            with self.assertRaises(ValueError): qualify(v,run,NOW,ValuationInputs(currency,D('.1'),tuple(map(D,flows)),'fixture','fixture'))

    def test_missing_valuation_and_business_plan(self):
        p=build_business_plan(BRIEF,a(),'base',NOW)
        self.assertIsNone(p.projection.project_npv); self.assertIsNone(p.projection.monthly_irr)
        self.assertEqual(p.market_status,'INSUFFICIENT_EVIDENCE'); self.assertFalse(p.financial_execution_authorized)
        self.assertEqual(p.status,'DRAFT_HUMAN_REVIEW_REQUIRED')

    def test_funding_gap_no_permission(self):
        v=a(2);v=replace(v,base=replace(v.base,opening_equity=D(0)))
        p=build_business_plan(BRIEF,v,'base',NOW)
        self.assertGreater(p.projection.peak_funding_gap,D(0));self.assertFalse(p.projection.financial_execution_authorized)

    def test_deterministic_under_decimal_context(self):
        v=a(); p=build_business_plan(BRIEF,v,'base',NOW)
        with localcontext() as ctx:
            ctx.prec=8
            self.assertEqual(p,build_business_plan(BRIEF,v,'base',NOW))

    def test_invalid_brief_and_valuation(self):
        with self.assertRaises(ValueError): BusinessBrief('','x','x','x',())
        for flows in ((D(0),D(100)),(D('-100'),D('NaN')),[-100,110]):
            with self.assertRaises(ValueError): ValuationInputs('BRL',D('.1'),flows,'fixture','fixture')
