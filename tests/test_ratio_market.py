"""The share price, exchange rate and number of shares of a fiscal year end."""

from datetime import date
from decimal import Decimal

from financials.statement_years import StatementYear
from ratios.inputs import Line
from ratios.market import market_inputs, split_suspected_years
from ratios.reasons import Reason
from valuation.fiscal_year_prices import FiscalYearPrices, Listing

END = date(2025, 12, 31)


def test_the_close_of_the_fiscal_year_end():
    market = market_inputs(
        {END: Decimal(20), date(2025, 12, 30): Decimal(19)}, END, shares_diluted=Decimal(50)
    )
    assert (market.price, market.price_date, market.fx_rate) == (Decimal(20), END, 1)
    assert market.market_cap == Decimal(1000)


def test_the_last_session_before_a_fiscal_year_ending_on_a_holiday():
    closes = {date(2025, 12, 29): Decimal(18), date(2026, 1, 2): Decimal(25)}
    market = market_inputs(closes, END, shares_diluted=Decimal(50))
    assert (market.price, market.price_date) == (Decimal(18), date(2025, 12, 29))


def test_no_session_within_a_week_gives_no_price():
    market = market_inputs({date(2025, 12, 20): Decimal(18)}, END, shares_diluted=Decimal(50))
    assert (market.price, market.blocking_reason) == (None, Reason.NO_PRICE)


def test_a_price_in_pence_is_read_in_pounds():
    market = market_inputs(
        {END: Decimal(2500)}, END, unit_factor=Decimal("0.01"), shares_diluted=Decimal(10)
    )
    assert market.share_price == Decimal(25)


def test_a_price_in_dollars_of_euro_statements_is_converted():
    fx = {date(2025, 12, 30): Decimal("0.85")}
    market = market_inputs({END: Decimal(100)}, END, fx=fx, shares_diluted=Decimal(10))
    assert market.fx_rate == Decimal("0.85")
    assert market.market_cap == Decimal(850)


def test_without_exchange_rate_there_is_no_market_figure():
    market = market_inputs({END: Decimal(100)}, END, fx={}, shares_diluted=Decimal(10))
    assert market.blocking_reason is Reason.NO_FX_RATE


def test_the_basic_number_of_shares_when_the_diluted_is_not_published():
    market = market_inputs({END: Decimal(10)}, END, shares_basic=Decimal(7))
    assert (market.shares, market.shares_kind) == (Decimal(7), "basic")


def test_a_suspected_split_leaves_the_market_figures_out():
    market = market_inputs({END: Decimal(10)}, END, shares_diluted=Decimal(7), split_suspected=True)
    assert market.blocking_reason is Reason.SHARE_SPLIT_SUSPECTED


def test_the_years_before_a_jump_of_the_shares_are_suspected():
    shares = {
        date(2021, 12, 31): Decimal(1000),
        date(2022, 12, 31): Decimal(990),
        date(2023, 12, 31): Decimal(3960),  # a 4-for-1 split
        date(2024, 12, 31): Decimal(3950),
    }
    assert split_suspected_years(shares) == {date(2021, 12, 31), date(2022, 12, 31)}


def test_a_reverse_split_is_suspected_too_and_small_changes_are_not():
    assert split_suspected_years(
        {date(2023, 12, 31): Decimal(1000), date(2024, 12, 31): Decimal(100)}
    ) == {date(2023, 12, 31)}
    assert (
        split_suspected_years(
            {date(2023, 12, 31): Decimal(1000), date(2024, 12, 31): Decimal(1500)}
        )
        == set()
    )


# ── The adapter: closes and rates of the listing ──────────────────────────────


class FakeRates:
    def __init__(self, rates):
        self.rates_by_pair = rates
        self.calls = []

    async def rates(self, base, quote, start=None, end=None):
        self.calls.append((base, quote))
        return self.rates_by_pair.get((base, quote), {})


def statement_year(end, currency="EUR", shares=Decimal(100)):
    return StatementYear(end, currency, "esef", {"shares_diluted": Line(shares, "esef")})


def prices(closes, fx=None) -> FiscalYearPrices:
    reader = FiscalYearPrices(session_factory=None, fx_rates=fx)

    async def stored_closes(listing_id, start, end):
        return closes

    reader.closes = stored_closes
    return reader


def listing(currency):
    return Listing(1, 2, "X", None, currency, "XPAR")


async def test_a_listing_in_the_currency_of_its_statements():
    figures = await prices({END: Decimal(10)}).market(listing("EUR"), [statement_year(END)])
    assert figures[END].market_cap == Decimal(1000)


async def test_a_listing_in_pence_of_statements_in_pounds():
    years = [statement_year(END, "GBP")]
    figures = await prices({END: Decimal(1000)}).market(listing("GBp"), years)
    assert figures[END].share_price == Decimal(10)


async def test_a_listing_in_dollars_of_statements_in_euros_reads_the_stored_rates():
    fx = FakeRates({("USD", "EUR"): {END: Decimal("0.9")}})
    figures = await prices({END: Decimal(10)}, fx).market(listing("USD"), [statement_year(END)])
    assert figures[END].market_cap == Decimal(900)
    assert fx.calls == [("USD", "EUR")]


async def test_without_rates_or_with_a_listing_of_unknown_currency_no_market_figure():
    for currency, fx in (("USD", None), (None, FakeRates({}))):
        figures = await prices({END: Decimal(10)}, fx).market(
            listing(currency), [statement_year(END)]
        )
        assert figures[END].blocking_reason is Reason.NO_FX_RATE, currency


async def test_a_rate_between_two_currencies():
    fx = FakeRates({("USD", "EUR"): {date(2025, 12, 29): Decimal("0.9")}})
    reader = prices({}, fx)
    assert await reader.rate("EUR", "EUR", END) == 1
    assert await reader.rate("USD", "EUR", END) == Decimal("0.9")
    assert await reader.rate("CHF", "EUR", END) is None
    assert await reader.rate(None, "EUR", END) is None
    assert await prices({}).rate("USD", "EUR", END) is None


async def test_the_years_before_a_split_get_no_market_figure():
    before, after = date(2023, 12, 31), date(2024, 12, 31)
    years = [statement_year(after, shares=Decimal(400)), statement_year(before)]
    figures = await prices({before: Decimal(40), after: Decimal(10)}).market(listing("EUR"), years)
    assert figures[before].blocking_reason is Reason.SHARE_SPLIT_SUSPECTED
    assert figures[after].market_cap == Decimal(4000)
