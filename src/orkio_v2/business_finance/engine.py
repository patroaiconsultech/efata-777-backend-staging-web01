"""EFATA-DG05 C01: deterministic cash-basis collection, accrual DRE and balance.
Single currency, immediate collections/payments, no debt or working capital.
All monetary inputs are Decimal; round each posting to cents, HALF_EVEN.
Negative cash is a funding gap, not an assumed credit facility.
"""
from dataclasses import dataclass
from decimal import Decimal, Context, ROUND_HALF_EVEN, localcontext

D = Decimal
ZERO = D('0')
ONE = D('1')
CTX = Context(prec=40, rounding=ROUND_HALF_EVEN)
VERSION = 'dg05.financial.v0.1-proposed'


def validate(x: Decimal, low=ZERO, high=D('1000000000000')):
    if not isinstance(x, Decimal) or not x.is_finite() or not low <= x <= high:
        raise ValueError('invalid Decimal input')
    if x.as_tuple().exponent < -12:
        raise ValueError('excess precision')


def money(x):
    return x.quantize(D('.01'), rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True)
class AssumptionSet:
    currency: str
    months: int
    opening_equity: Decimal
    opening_customers: Decimal
    monthly_new_customers: Decimal
    churn: Decimal
    price: Decimal
    variable_cost: Decimal
    fixed_cost: Decimal
    monthly_capex: Decimal
    depreciation: Decimal
    profit_tax: Decimal
    monthly_discount: Decimal
    inflation: Decimal
    version: str = VERSION

    def __post_init__(self):
        if self.version != VERSION or self.currency not in ('BRL', 'USD', 'EUR') or type(self.months) is not int or not 1 <= self.months <= 120:
            raise ValueError('unsupported version, currency or horizon')
        for name in ('opening_equity','opening_customers','monthly_new_customers','price','variable_cost','fixed_cost','monthly_capex','depreciation'):
            validate(getattr(self, name))
        for name in ('churn','profit_tax','monthly_discount'):
            validate(getattr(self, name), ZERO, ONE)
        validate(self.inflation, ZERO, D('.1'))
        if self.opening_equity != money(self.opening_equity):
            raise ValueError('opening equity must be in cents')


@dataclass(frozen=True)
class FinancialStatement:
    month: int
    customers: Decimal
    revenue: Decimal
    variable_cost: Decimal
    fixed_cost: Decimal
    ebitda: Decimal
    depreciation: Decimal
    tax: Decimal
    net_income: Decimal
    opening_cash: Decimal
    operating_cash_flow: Decimal
    investing_cash_flow: Decimal
    closing_cash: Decimal
    fixed_assets: Decimal
    liabilities: Decimal
    equity: Decimal
    funding_gap: Decimal

    @property
    def assets(self):
        with localcontext(CTX):
            return self.closing_cash + self.fixed_assets


@dataclass(frozen=True)
class FinancialScenario:
    name: str
    assumptions: AssumptionSet
    statements: tuple[FinancialStatement, ...]
    version: str = VERSION


def project(name: str, a: AssumptionSet) -> FinancialScenario:
    if name not in ('pessimistic','base','optimistic'):
        raise ValueError('unsupported scenario')
    with localcontext(CTX):
        cash = equity = a.opening_equity
        customers, ppe = a.opening_customers, ZERO
        rows = []
        for month in range(1, a.months + 1):
            customers = (customers * (ONE - a.churn) + a.monthly_new_customers).quantize(D('.000001'))
            inflation = (ONE + a.inflation) ** (month - 1)
            rev = money(customers * a.price * inflation)
            variable = money(customers * a.variable_cost * inflation)
            fixed = money(a.fixed_cost * inflation)
            ebitda = rev - variable - fixed
            capex = money(a.monthly_capex * inflation)
            dep = min(money(a.depreciation), ppe + capex)
            ppe += capex - dep
            ebt = ebitda - dep
            tax = money(max(ZERO, ebt) * a.profit_tax)
            profit = ebt - tax
            ocf = profit + dep
            opening = cash
            cash += ocf - capex
            equity += profit
            # Signed cash is a diagnostic projection; negative cash is not a valid statutory balance.
            gap = max(ZERO, -cash)
            row = FinancialStatement(month, customers, rev, variable, fixed, ebitda, dep, tax, profit, opening, ocf, -capex, cash, ppe, ZERO, equity, gap)
            if row.assets != row.liabilities + row.equity or cash != opening + ocf - capex:
                raise ArithmeticError('reconciliation failed')
            rows.append(row)
        return FinancialScenario(name, a, tuple(rows))


def npv(rate: Decimal, flows: tuple[Decimal, ...]) -> Decimal:
    validate(rate, D('-.99'), D('100'))
    if not 1 <= len(flows) <= 121:
        raise ValueError('unsupported cash flow length')
    for x in flows:
        validate(x, D('-1e30'), D('1e30'))
    with localcontext(CTX):
        return _npv_unchecked(rate, flows)


def _npv_unchecked(rate, flows):
    return sum((x / (ONE + rate) ** i for i, x in enumerate(flows)), ZERO)


def irr(flows: tuple[Decimal, ...]) -> Decimal | None:
    """Monthly IRR for conventional flows only, within [-.99, 100]."""
    npv(ZERO, flows)  # validation
    if flows[0] >= ZERO or any(x < ZERO for x in flows[1:]) or not any(x > ZERO for x in flows[1:]):
        return None
    with localcontext(CTX):
        lo, hi = D('-.99'), D('100')
        if npv(lo, flows) < ZERO or npv(hi, flows) > ZERO:
            return None
        for _ in range(150):
            mid = (lo + hi) / 2
            if _npv_unchecked(mid, flows) > ZERO:
                lo = mid
            else:
                hi = mid
        return ((lo + hi) / 2).quantize(D('.000000000001'))
