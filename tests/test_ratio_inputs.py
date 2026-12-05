"""The inputs of the ratio engines: what stops a figure, and what is said about it."""

from datetime import date
from decimal import Decimal

import pytest

from ratios.inputs import (
    DAYS,
    PRICES,
    RATIO,
    ConceptChange,
    Line,
    MarketInputs,
    Measure,
    Operands,
    YearInputs,
    add,
    multiply,
    subtract,
)
from ratios.reasons import Reason


def year(end: date, source: str = "sec", **lines: object) -> YearInputs:
    return YearInputs(
        end,
        "EUR",
        {
            name: value if isinstance(value, Line) else Line(Decimal(str(value)), source)
            for name, value in lines.items()
        },
        classified_balance_sheet=True,
    )


N = date(2025, 12, 31)
N1 = date(2024, 12, 31)


def test_a_published_line_gives_a_value_and_its_source():
    operands = Operands(RATIO)
    current = year(N, revenue=200, net_income=20)
    value = operands.divide(operands.line(current, "net_income"), operands.line(current, "revenue"))
    measure = operands.result(value)
    assert measure == Measure(Decimal("0.1"), RATIO, sources=frozenset({"sec"}))
    assert not measure.mixed_sources


def test_a_missing_line_is_named_and_never_counted_as_zero():
    operands = Operands(RATIO)
    current = year(N, revenue=200)
    value = operands.divide(operands.line(current, "net_income"), operands.line(current, "revenue"))
    measure = operands.result(value)
    assert measure.value is None
    assert measure.reason is Reason.LINE_NOT_PUBLISHED
    assert measure.missing == ("net_income",)


def test_a_zero_denominator_gives_its_reason():
    operands = Operands(RATIO)
    current = year(N, revenue=0, net_income=20)
    measure = operands.result(
        operands.divide(operands.line(current, "net_income"), operands.line(current, "revenue"))
    )
    assert (measure.value, measure.reason) == (None, Reason.ZERO_DENOMINATOR)


def test_an_average_needs_the_year_before():
    operands = Operands(RATIO)
    measure = operands.result(operands.average(year(N, total_assets=100), None, "total_assets"))
    assert measure.reason is Reason.NO_PREVIOUS_YEAR


def test_an_average_is_the_mean_of_the_opening_and_closing_balance():
    operands = Operands(RATIO)
    value = operands.average(year(N, total_assets=120), year(N1, total_assets=80), "total_assets")
    assert value == Decimal(100)


def test_lines_of_two_sources_are_said_mixed():
    operands = Operands(RATIO)
    current = year(N, revenue=Line(Decimal(200), "esef"), net_income=Line(Decimal(20), "yahoo"))
    measure = operands.result(
        operands.divide(operands.line(current, "net_income"), operands.line(current, "revenue"))
    )
    assert measure.sources == {"esef", "yahoo"}
    assert measure.mixed_sources


def test_the_share_price_is_not_a_second_statement_source():
    assert not Measure(Decimal(1), RATIO, sources=frozenset({"sec", PRICES})).mixed_sources


def test_a_derived_line_is_named():
    operands = Operands(RATIO)
    current = year(
        N,
        tax_provision=20,
        income_before_tax=Line(Decimal(100), "esef", derived=True),
    )
    measure = operands.result(
        operands.divide(
            operands.line(current, "tax_provision"), operands.line(current, "income_before_tax")
        )
    )
    assert measure.value == Decimal("0.2")
    assert measure.derived_inputs == ("income_before_tax",)


def test_a_line_read_from_another_concept_is_said_or_stops_a_strict_figure():
    current = YearInputs(
        N,
        "EUR",
        {
            "ppe_net": Line(
                Decimal(120), "esef", "PropertyPlantAndEquipmentIncludingRightofuseAssets"
            )
        },
        concept_changes={
            "ppe_net": ConceptChange(
                "PropertyPlantAndEquipment", "PropertyPlantAndEquipmentIncludingRightofuseAssets"
            )
        },
    )
    previous = year(N1, "esef", ppe_net=100)

    lenient = Operands(DAYS)
    measure = lenient.result(lenient.average(current, previous, "ppe_net"))
    assert measure.value == Decimal(110)
    assert measure.warnings == (
        "ppe_net read from PropertyPlantAndEquipmentIncludingRightofuseAssets in 2025 "
        "and from PropertyPlantAndEquipment in 2024",
    )

    strict = Operands(RATIO, strict_concepts=True)
    measure = strict.result(strict.average(current, previous, "ppe_net"))
    assert (measure.value, measure.reason) == (None, Reason.CONCEPT_CHANGED)


def test_an_unclassified_balance_sheet_comes_before_a_missing_line():
    operands = Operands(RATIO)
    bank = YearInputs(N, "EUR", {}, classified_balance_sheet=False)
    operands.classified(bank)
    operands.line(bank, "total_current_assets")
    assert operands.result(None).reason is Reason.UNCLASSIFIED_BALANCE_SHEET


def test_short_term_investments_not_published_count_as_zero_with_a_warning():
    operands = Operands(RATIO)
    assert operands.zero_if_absent(year(N), "short_term_investments") == 0
    assert operands.result(Decimal(1)).warnings == (
        "short_term_investments not published: counted as zero",
    )


@pytest.mark.parametrize(
    ("market", "reason"),
    [
        (None, Reason.NO_PRICE),
        (MarketInputs(None, None, Decimal(10)), Reason.NO_PRICE),
        (MarketInputs(Decimal(5), N, None), Reason.NO_SHARES),
        (MarketInputs(Decimal(5), N, Decimal(10), fx_rate=None), Reason.NO_FX_RATE),
        (
            MarketInputs(Decimal(5), N, Decimal(10), reason=Reason.SHARE_SPLIT_SUSPECTED),
            Reason.SHARE_SPLIT_SUSPECTED,
        ),
    ],
)
def test_market_figures_without_price_shares_or_rate_give_the_reason(market, reason):
    operands = Operands(RATIO)
    assert operands.market(market) is None
    assert operands.result(None).reason is reason


def test_the_market_value_is_in_the_currency_of_the_statements():
    market = MarketInputs(Decimal("2"), N, Decimal("1000"), fx_rate=Decimal("0.9"))
    assert market.share_price == Decimal("1.8")
    assert market.market_cap == Decimal("1800")


def test_the_basic_number_of_shares_is_said():
    operands = Operands(RATIO)
    operands.market(MarketInputs(Decimal(2), N, Decimal(10), shares_kind="basic"))
    assert operands.result(Decimal(1)).warnings == ("market value on the basic number of shares",)


def test_a_value_without_reason_is_a_programming_error():
    with pytest.raises(ValueError):
        Operands(RATIO).result(None)


def test_arithmetic_propagates_a_missing_term():
    assert add(Decimal(1), None) is None
    assert add(Decimal(1), Decimal(2)) == 3
    assert subtract(None, Decimal(1)) is None
    assert multiply(Decimal(2), Decimal(3)) == 6
