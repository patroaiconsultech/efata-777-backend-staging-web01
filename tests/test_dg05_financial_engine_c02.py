"""EFATA-DG05 C02 synthetic tests; no network, tenant or DB."""
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal as D, localcontext
from orkio_v2.business_finance.engine import AssumptionSet, project, npv, irr
from orkio_v2.business_finance.advanced import AdvancedAssumptions, EvidenceReference, project_advanced, required_fields, digest


def a(n=60, **kw):
    b=AssumptionSet('BRL',n,D('10000'),D('0'),D('10'),D('.05'),D('100'),D('20'),D('300'),D('100'),D('10'),D('.2'),D('.01'),D('0'))
    z=(D('0'),)*n
    return replace(AdvancedAssumptions(b,1,1,D('.01'),z,z,z),**kw)


class AdvancedTests(unittest.TestCase):
    def test_known_ledger(self):
        v=a(2,debt_draws=(D('1000'),D('0')),principal_payments=(D('0'),D('100')))
        r,s=project_advanced('base',v).ledger
        self.assertEqual((r.receivables,r.payables,r.interest,r.profit_tax,r.net_income,r.closing_cash,r.fixed_assets,r.debt,r.equity),tuple(map(D,['1000','500','10','96','384','10794','90','1000','10384'])))
        self.assertEqual((s.receipts,s.operating_payments,s.debt,s.interest,s.principal_payment),tuple(map(D,['1000','500','900','10','100'])))

    def test_sixty_month_reconciliation(self):
        for lag in (0,1,3,12):
            v=a(receivable_lag=lag,payable_lag=2)
            rows=project_advanced('base',v).ledger
            self.assertEqual(len(rows),60)
            ar=ap=D(0)
            for r in rows:
                self.assertEqual(r.assets,r.liabilities+r.equity)
                self.assertEqual(r.closing_cash,r.opening_cash+r.operating_cash_flow+r.investing_cash_flow+r.financing_cash_flow)
                self.assertEqual(r.operating_cash_flow,r.net_income+r.depreciation-(r.receivables-ar)+(r.payables-ap))
                ar,ap=r.receivables,r.payables

    def test_c01_parity_immediate(self):
        v=a(receivable_lag=0,payable_lag=0)
        for x,y in zip(project('base',v.base).statements,project_advanced('base',v).ledger):
            for k in ('revenue','ebitda','net_income','closing_cash','equity','fixed_assets','operating_cash_flow'):
                self.assertEqual(getattr(x,k),getattr(y,k))

    def test_lag_impacts_liquidity(self):
        v=a(3,payable_lag=0)
        self.assertLess(project_advanced('base',replace(v,receivable_lag=2)).ledger[0].closing_cash,project_advanced('base',replace(v,receivable_lag=0)).ledger[0].closing_cash)

    def test_payable_lag(self):
        v=a(3,receivable_lag=0)
        self.assertGreater(project_advanced('base',replace(v,payable_lag=2)).ledger[0].closing_cash,project_advanced('base',replace(v,payable_lag=0)).ledger[0].closing_cash)

    def test_equity_injection_not_revenue(self):
        v=a(1,equity_injections=(D('1000'),))
        x=project_advanced('base',v).ledger[0]; y=project_advanced('base',a(1)).ledger[0]
        self.assertEqual(x.net_income,y.net_income)
        self.assertEqual(x.equity-y.equity,D('1000'))
        self.assertEqual(x.closing_cash-y.closing_cash,D('1000'))

    def test_debt_overpayment(self):
        with self.assertRaises(ValueError): project_advanced('base',a(1,principal_payments=(D('1'),)))

    def test_bad_inputs(self):
        for kw in ({'receivable_lag':True},{'payable_lag':13},{'monthly_interest':D('NaN')},{'monthly_interest':D('Infinity')},{'monthly_interest':D('-1')},{'debt_draws':(D('.001'),)},{'debt_draws':(1.0,)},{'debt_draws':()},{'equity_injections':(D('-1'),)}):
            with self.subTest(kw=kw),self.assertRaises(ValueError): a(1,**kw)

    def test_evidence(self):
        v=a(1)
        r=project_advanced('base',v)
        self.assertEqual(r.evidence_status,'INSUFFICIENT_EVIDENCE')
        self.assertEqual(set(r.missing_evidence),required_fields())
        e=EvidenceReference('fixture','synthetic test',date(2026,11,27),'BR','synthetic','LOW','ASSUMPTION')
        full=replace(v,evidence=(e,),bindings=tuple((k,'fixture') for k in sorted(required_fields())))
        self.assertEqual(project_advanced('base',full).evidence_status,'REFERENCES_DECLARED_NOT_VERIFIED')
        self.assertNotEqual(digest(v),digest(full))
        for bindings in ((('base.price','missing'),),(('x','fixture'),),(('base.price','fixture'),('base.price','fixture'))):
            with self.assertRaises(ValueError): replace(v,evidence=(e,),bindings=bindings)

    def test_no_implicit_funding(self):
        v=a(2); v=replace(v,base=replace(v.base,opening_equity=D('0')))
        r=project_advanced('base',v)
        self.assertEqual(r.liquidity_status,'UNFUNDED_SHORTFALL')
        self.assertEqual(r.ledger[0].debt,D('0'))
        self.assertEqual(r.approval_status,'HUMAN_REVIEW_REQUIRED')

    def test_tax_loss(self):
        v=a(1); v=replace(v,base=replace(v.base,fixed_cost=D('2000')))
        self.assertEqual(project_advanced('base',v).ledger[0].profit_tax,D('0'))

    def test_repeatability(self):
        v=a(); x=project_advanced('base',v)
        with localcontext() as ctx:
            ctx.prec=7
            self.assertEqual(x,project_advanced('base',v))

    def test_scenario_and_discount(self):
        v=a(60)
        low=replace(v,base=replace(v.base,price=D('80'),churn=D('.1')))
        high=replace(v,base=replace(v.base,price=D('120')))
        self.assertLess(project_advanced('pessimistic',low).ledger[-1].closing_cash,project_advanced('base',v).ledger[-1].closing_cash)
        self.assertGreater(project_advanced('optimistic',high).ledger[-1].closing_cash,project_advanced('base',v).ledger[-1].closing_cash)
        self.assertEqual(npv(D('.1'),(D('-100'),D('110'))),D('0'))
        self.assertEqual(irr((D('-100'),D('121'),D('0'))),D('.21'))

if __name__=='__main__': unittest.main()
