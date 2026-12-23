"""The ratios of a fiscal year: pure calculations on ``YearInputs`` and ``MarketInputs``.

Five families, each a mapping of a key to a ``Measure``. The formulas (their conventions
are those of ``ratios/inputs.py``; ``tests/test_ratios_reference.py`` checks them against
the figures of FinanceToolkit on fixed statements, the deliberate differences tested
apart):

Profitability (``ratio``)
    gross_margin = gross profit / revenue
    operating_margin = operating income / revenue
    ebitda_margin = (operating income + D&A) / revenue
    net_margin = net income / revenue
    roa = net income / mean total assets
    roe = net income / mean total equity
    roic = operating income x (1 - t) / (mean total equity + mean total debt), with
        t = tax / income before tax bounded to [0, 1], and 0 for a loss before tax
    effective_tax_rate = tax / income before tax, none for a loss before tax

Liquidity (``times``, closing balance; none for an unclassified balance sheet)
    current_ratio = current assets / current liabilities
    quick_ratio = (cash + short-term investments + receivables) / current liabilities
    cash_ratio = (cash + short-term investments) / current liabilities
    operating_cash_flow_ratio = operating cash flow / current liabilities

Efficiency (mean balances)
    asset_turnover = revenue / mean total assets
    fixed_asset_turnover = revenue / mean net PP&E
    dso = mean receivables / revenue x 365
    dio = mean inventory / cost of revenue x 365
    dpo = mean payables / cost of revenue x 365
    cash_conversion_cycle = dso + dio - dpo

Solvency (closing balance)
    debt_to_equity = total debt / total equity
    debt_to_assets = total debt / total assets
    net_debt_to_ebitda = (total debt - cash - short-term investments) / EBITDA
    interest_coverage = operating income / interest expense

Valuation (the share price of the fiscal year end)
    market_cap = price x exchange rate x shares
    pe = price / (net income / shares), kept when negative
    peg = pe / the growth in percent of the diluted EPS over the year before; none when it
        does not grow or starts from a loss
    pb = market cap / total equity
    ps = market cap / revenue
    enterprise_value = market cap + total debt (+ minority interests when published)
        - cash - short-term investments
    ev_ebitda = enterprise value / EBITDA
    ev_ebit = enterprise value / operating income
    ev_sales = enterprise value / revenue
    ev_fcf = enterprise value / (operating cash flow - capex)
    fcf_yield = (operating cash flow - capex) / market cap
    dividend_yield = dividends paid / market cap
    eps = diluted EPS, as published (``per_share``)
    dividend_per_share = dividend of the fiscal year, as published by the filing: under
        IFRS the one proposed after the year end, without the interim dividends
    payout_ratio = dividend per share / diluted EPS, none for a loss
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

from ratios.inputs import (
    AMOUNT,
    DAYS,
    DAYS_PER_YEAR,
    ONE,
    PER_SHARE,
    RATIO,
    TIMES,
    ZERO,
    MarketInputs,
    Measure,
    Operands,
    YearInputs,
    add,
    multiply,
    subtract,
)
from ratios.market import split_suspected_years
from ratios.reasons import Reason

Family = dict[str, Measure]

PROFITABILITY = "profitability"
LIQUIDITY = "liquidity"
EFFICIENCY = "efficiency"
SOLVENCY = "solvency"
VALUATION = "valuation"
PERCENT = Decimal(100)
PROPOSED_DIVIDEND = "DividendsProposed"
PAID_DIVIDEND = "CommonStockDividendsPerShareCashPaid"


# ── Shared pieces ─────────────────────────────────────────────────────────────


def ebitda(operands: Operands, year: YearInputs) -> Decimal | None:
    """Operating income + depreciation and amortization, for every source."""
    return add(
        operands.line(year, "operating_income"),
        operands.line(year, "depreciation_amortization"),
    )


def cost_of_revenue(operands: Operands, year: YearInputs) -> Decimal | None:
    """Revenue - gross profit: none without a gross profit (a bank, costs by nature)."""
    return subtract(operands.line(year, "revenue"), operands.line(year, "gross_profit"))


def net_debt(operands: Operands, year: YearInputs) -> Decimal | None:
    """Total debt - cash - short-term investments."""
    cash = add(
        operands.line(year, "cash_and_equivalents"),
        operands.zero_if_absent(year, "short_term_investments"),
    )
    return subtract(operands.line(year, "total_debt"), cash)


def tax_rate_for_roic(operands: Operands, year: YearInputs) -> Decimal | None:
    """The effective tax rate bounded to [0, 1]; 0 for a loss before tax."""
    tax = operands.line(year, "tax_provision")
    before_tax = operands.line(year, "income_before_tax")
    if tax is None or before_tax is None:
        return None
    if before_tax <= 0:
        return ZERO
    return min(max(tax / before_tax, ZERO), ONE)


def _quotient(
    unit: str,
    numerator: Callable[[Operands], Decimal | None],
    denominator: Callable[[Operands], Decimal | None],
    *,
    classified: YearInputs | None = None,
    scale: Decimal = ONE,
) -> Measure:
    operands = Operands(unit)
    if classified is not None:
        operands.classified(classified)
    value = operands.divide(numerator(operands), denominator(operands))
    return operands.result(value * scale if value is not None else None)


# ── Profitability ─────────────────────────────────────────────────────────────


def profitability(year: YearInputs, previous: YearInputs | None) -> Family:
    def of_revenue(numerator: Callable[[Operands], Decimal | None]) -> Measure:
        return _quotient(RATIO, numerator, lambda o: o.line(year, "revenue"))

    def roic() -> Measure:
        operands = Operands(RATIO)
        rate = tax_rate_for_roic(operands, year)
        operating_income = operands.line(year, "operating_income")
        nopat = multiply(operating_income, ONE - rate) if rate is not None else None
        capital = add(
            operands.average(year, previous, "total_equity"),
            operands.average(year, previous, "total_debt"),
        )
        return operands.result(operands.divide(nopat, capital))

    def effective_tax_rate() -> Measure:
        operands = Operands(RATIO)
        tax = operands.line(year, "tax_provision")
        before_tax = operands.line(year, "income_before_tax")
        if before_tax is not None and before_tax <= 0:
            operands.stop(Reason.NON_POSITIVE_INCOME_BEFORE_TAX)
        return operands.result(operands.divide(tax, before_tax))

    return {
        "gross_margin": of_revenue(lambda o: o.line(year, "gross_profit")),
        "operating_margin": of_revenue(lambda o: o.line(year, "operating_income")),
        "ebitda_margin": of_revenue(lambda o: ebitda(o, year)),
        "net_margin": of_revenue(lambda o: o.line(year, "net_income")),
        "roa": _quotient(
            RATIO,
            lambda o: o.line(year, "net_income"),
            lambda o: o.average(year, previous, "total_assets"),
        ),
        "roe": _quotient(
            RATIO,
            lambda o: o.line(year, "net_income"),
            lambda o: o.average(year, previous, "total_equity"),
        ),
        "roic": roic(),
        "effective_tax_rate": effective_tax_rate(),
    }


# ── Liquidity ─────────────────────────────────────────────────────────────────


def liquidity(year: YearInputs) -> Family:
    def of_current_liabilities(numerator: Callable[[Operands], Decimal | None]) -> Measure:
        return _quotient(
            TIMES,
            numerator,
            lambda o: o.line(year, "total_current_liabilities"),
            classified=year,
        )

    def cash(o: Operands) -> Decimal | None:
        return add(
            o.line(year, "cash_and_equivalents"), o.zero_if_absent(year, "short_term_investments")
        )

    return {
        "current_ratio": of_current_liabilities(lambda o: o.line(year, "total_current_assets")),
        "quick_ratio": of_current_liabilities(
            lambda o: add(cash(o), o.line(year, "accounts_receivable"))
        ),
        "cash_ratio": of_current_liabilities(cash),
        "operating_cash_flow_ratio": of_current_liabilities(
            lambda o: o.line(year, "operating_cashflow")
        ),
    }


# ── Efficiency ────────────────────────────────────────────────────────────────


def efficiency(year: YearInputs, previous: YearInputs | None) -> Family:
    def days(balance: str, flow: Callable[[Operands], Decimal | None]) -> Measure:
        return _quotient(
            DAYS,
            lambda o: o.average(year, previous, balance),
            flow,
            scale=DAYS_PER_YEAR,
        )

    dso = days("accounts_receivable", lambda o: o.line(year, "revenue"))
    dio = days("inventory", lambda o: cost_of_revenue(o, year))
    dpo = days("accounts_payable", lambda o: cost_of_revenue(o, year))

    return {
        "asset_turnover": _quotient(
            TIMES,
            lambda o: o.line(year, "revenue"),
            lambda o: o.average(year, previous, "total_assets"),
        ),
        "fixed_asset_turnover": _quotient(
            TIMES,
            lambda o: o.line(year, "revenue"),
            lambda o: o.average(year, previous, "ppe_net"),
        ),
        "dso": dso,
        "dio": dio,
        "dpo": dpo,
        "cash_conversion_cycle": cash_conversion_cycle(dso, dio, dpo),
    }


def cash_conversion_cycle(dso: Measure, dio: Measure, dpo: Measure) -> Measure:
    """DSO + DIO - DPO: none when one of the three is none, with its reason."""
    parts = (dso, dio, dpo)
    sources = frozenset().union(*(part.sources for part in parts))
    derived = tuple(dict.fromkeys(name for part in parts for name in part.derived_inputs))
    warnings = tuple(dict.fromkeys(text for part in parts for text in part.warnings))
    blocked = next((part for part in parts if part.value is None), None)
    if blocked is not None:
        missing = tuple(dict.fromkeys(name for part in parts for name in part.missing))
        return Measure(None, DAYS, blocked.reason, missing, sources, derived, warnings)
    assert dso.value is not None and dio.value is not None and dpo.value is not None
    return Measure(dso.value + dio.value - dpo.value, DAYS, None, (), sources, derived, warnings)


# ── Solvency ──────────────────────────────────────────────────────────────────


def solvency(year: YearInputs) -> Family:
    def interest_coverage() -> Measure:
        operands = Operands(TIMES)
        interest = operands.line(year, "interest_expense")
        return operands.result(
            operands.divide(
                operands.line(year, "operating_income"),
                abs(interest) if interest is not None else None,
            )
        )

    return {
        "debt_to_equity": _quotient(
            TIMES, lambda o: o.line(year, "total_debt"), lambda o: o.line(year, "total_equity")
        ),
        "debt_to_assets": _quotient(
            RATIO, lambda o: o.line(year, "total_debt"), lambda o: o.line(year, "total_assets")
        ),
        "net_debt_to_ebitda": _quotient(
            TIMES, lambda o: net_debt(o, year), lambda o: ebitda(o, year)
        ),
        "interest_coverage": interest_coverage(),
    }


# ── Valuation ─────────────────────────────────────────────────────────────────


def enterprise_value(operands: Operands, year: YearInputs, market: MarketInputs) -> Decimal | None:
    value = add(market.market_cap, net_debt(operands, year))
    if "minority_interest" in year.lines:
        value = add(value, operands.line(year, "minority_interest"))
    else:
        operands.warn("minority interests not published: not added")
    return value


def earnings_growth(
    operands: Operands, year: YearInputs, previous: YearInputs | None
) -> Decimal | None:
    """The growth of the diluted EPS over the year before (0.1 for 10 %), if positive."""
    current = operands.line(year, "eps_diluted")
    before = operands.previous_line(year, previous, "eps_diluted")
    if previous is None or current is None or before is None:
        return None
    shares = {
        item.period_end: line.value
        for item in (year, previous)
        if (line := item.lines.get("shares_diluted") or item.lines.get("shares_basic"))
    }
    if split_suspected_years(shares):
        operands.stop(Reason.SHARE_SPLIT_SUSPECTED)
        return None
    if before <= 0 or current <= before:
        operands.stop(Reason.NON_POSITIVE_GROWTH)
        return None
    return current / before - ONE


def dividend_per_share(operands: Operands, year: YearInputs) -> Decimal | None:
    value = operands.line(year, "dividend_per_share")
    line = year.lines.get("dividend_per_share")
    if line is not None and (line.concept or "").startswith(PROPOSED_DIVIDEND):
        operands.warn("dividend proposed for the year: interim dividends paid are not in it")
    if line is not None and line.concept == PAID_DIVIDEND:
        operands.warn("dividend paid in the year: the one declared is not published")
    return value


def payout_ratio(operands: Operands, year: YearInputs) -> Decimal | None:
    dividend = dividend_per_share(operands, year)
    earnings = operands.line(year, "eps_diluted")
    if earnings is not None and earnings < 0:
        operands.stop(Reason.NON_POSITIVE_AMOUNT)
        return None
    return operands.divide(dividend, earnings)


def valuation(
    year: YearInputs, market: MarketInputs | None, previous: YearInputs | None = None
) -> Family:
    def measure(unit: str, compute: Callable[[Operands, MarketInputs], Decimal | None]) -> Measure:
        operands = Operands(unit)
        known = operands.market(market)
        return operands.result(compute(operands, known) if known is not None else None)

    def pe(o: Operands, m: MarketInputs) -> Decimal | None:
        earnings_per_share = o.divide(o.line(year, "net_income"), m.shares)
        return o.divide(m.share_price, earnings_per_share)

    def peg(o: Operands, m: MarketInputs) -> Decimal | None:
        multiple, growth = pe(o, m), earnings_growth(o, year, previous)
        if multiple is None or growth is None:
            return None
        # A loss of the group beside a rising EPS (discontinued operations, two sources).
        if multiple <= 0:
            o.stop(Reason.NON_POSITIVE_GROWTH)
            return None
        return multiple / (growth * PERCENT)

    def published(unit: str, compute: Callable[[Operands], Decimal | None]) -> Measure:
        """A figure that needs no share price."""
        operands = Operands(unit)
        return operands.result(compute(operands))

    def fcf(o: Operands) -> Decimal | None:
        return subtract(o.line(year, "operating_cashflow"), o.line(year, "capex"))

    return {
        "market_cap": measure(AMOUNT, lambda o, m: m.market_cap),
        "pe": measure(TIMES, pe),
        "peg": measure(TIMES, peg),
        "pb": measure(TIMES, lambda o, m: o.divide(m.market_cap, o.line(year, "total_equity"))),
        "ps": measure(TIMES, lambda o, m: o.divide(m.market_cap, o.line(year, "revenue"))),
        "enterprise_value": measure(AMOUNT, lambda o, m: enterprise_value(o, year, m)),
        "ev_ebitda": measure(
            TIMES, lambda o, m: o.divide(enterprise_value(o, year, m), ebitda(o, year))
        ),
        "ev_ebit": measure(
            TIMES,
            lambda o, m: o.divide(enterprise_value(o, year, m), o.line(year, "operating_income")),
        ),
        "ev_sales": measure(
            TIMES, lambda o, m: o.divide(enterprise_value(o, year, m), o.line(year, "revenue"))
        ),
        "ev_fcf": measure(TIMES, lambda o, m: o.divide(enterprise_value(o, year, m), fcf(o))),
        "fcf_yield": measure(RATIO, lambda o, m: o.divide(fcf(o), m.market_cap)),
        "dividend_yield": measure(
            RATIO, lambda o, m: o.divide(o.line(year, "dividends_paid"), m.market_cap)
        ),
        "eps": published(PER_SHARE, lambda o: o.line(year, "eps_diluted")),
        "dividend_per_share": published(PER_SHARE, lambda o: dividend_per_share(o, year)),
        "payout_ratio": published(RATIO, lambda o: payout_ratio(o, year)),
    }


# ── Everything ────────────────────────────────────────────────────────────────


def measure_ratios(
    year: YearInputs, previous: YearInputs | None, market: MarketInputs | None
) -> dict[str, Family]:
    """Every ratio of a fiscal year, by family. ``previous`` is the fiscal year before."""
    return {
        PROFITABILITY: profitability(year, previous),
        LIQUIDITY: liquidity(year),
        EFFICIENCY: efficiency(year, previous),
        SOLVENCY: solvency(year),
        VALUATION: valuation(year, market, previous),
    }
