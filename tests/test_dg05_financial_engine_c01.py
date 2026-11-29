"""EFATA-DG05 independent numerical examples and negative cases."""
import unittest
from dataclasses import replace
from decimal import Decimal as D, localcontext
from orkio_v2.business_finance.engine import AssumptionSet, project, npv, irr


def assumptions(**kw):
    a = AssumptionSet('BRL', 60, D('10000'), D('0'), D('10'), D('.05'), D('100'), D('20'), D('300'), D('100'), D('10'), D('.2'), D('.01'), D('0'))
    return replace(a, **kw)


class TestFinancialEngine(unittest.TestCase):
    def test_known_first_month(self):
        r = project('base', assumptions()).statements[0]
        self.assertEqual((r.revenue,r.ebitda,r.net_income,r.tax,r.closing_cash,r.fixed_assets,r.equity),tuple(map(D,['1000','500','392','98','10302','90','10392'])))

    def test_sixty_months(self):
        rows = project('base', assumptions()).statements
        self.assertEqual(len(rows),60)
        for r in rows:
            self.assertEqual(r.assets,r.liabilities+r.equity)
            self.assertEqual(r.closing_cash,r.opening_cash+r.operating_cash_flow+r.investing_cash_flow)
            self.assertEqual(r.net_income+r.depreciation,r.operating_cash_flow)

    def test_scenarios(self):
        base = project('base', assumptions()).statements[-1].closing_cash
        self.assertLess(project('pessimistic',assumptions(churn=D('.1'),price=D('80'))).statements[-1].closing_cash,base)
        self.assertGreater(project('optimistic',assumptions(price=D('120'))).statements[-1].closing_cash,base)

    def test_capex(self):
        self.assertLess(project('base', assumptions(monthly_capex=D('500'))).statements[-1].closing_cash,project('base',assumptions()).statements[-1].closing_cash)

    def test_gap_no_implied_debt(self):
        r = project('base',assumptions(opening_equity=D('0'),fixed_cost=D('2000'))).statements[0]
        self.assertGreater(r.funding_gap,D('0'))
        self.assertEqual(r.liabilities,D('0'))
        self.assertEqual(r.closing_cash,-r.funding_gap)

    def test_npv_known(self):
        self.assertEqual(npv(D('.1'),(D('-100'),D('110'))),D('0'))
        self.assertLess(npv(D('.2'),(D('-100'),D('110'))),D('0'))

    def test_irr_known(self):
        self.assertEqual(irr((D('-100'),D('110'))),D('.1'))
        self.assertEqual(irr((D('-100'),D('0'),D('121'))),D('.1'))

    def test_irr_ambiguous(self):
        self.assertIsNone(irr((D('-100'),D('230'),D('-132'))))

    def test_invalid(self):
        for kw in ({'months':0},{'churn':D('1.1')},{'price':D('NaN')},{'price':1.0},{'opening_equity':D('.001')}):
            with self.assertRaises(ValueError): assumptions(**kw)

    def test_repeatability(self):
        a = assumptions(inflation=D('.003'))
        result = project('base', a)
        with localcontext() as ctx:
            ctx.prec = 8
            self.assertEqual(project('base', a),result)

if __name__ == '__main__': unittest.main()
