"""The analysts' growth applied to the trailing EPS by the EPS model of the DCF (issue #99)."""

from datetime import date
from decimal import Decimal

import pytest

from valuation.eps_growth import next_year_growth, reported_part, trailing_eps_end

# TF1, Yahoo, 2026-12-22: 2026 against 2025, then 2027 against 2026.
G0, G1 = Decimal("-0.3982"), Decimal("-0.0135")


@pytest.mark.parametrize(
    "quarter_end, expected",
    [
        (date(2026, 12, 31), date(2026, 9, 30)),
        (date(2026, 6, 30), date(2026, 3, 31)),  # a month end stays a month end
        (date(2027, 5, 31), date(2027, 2, 28)),
        (date(2026, 12, 26), date(2026, 9, 26)),  # a 52/53-week year
        (None, None),
    ],
)
def test_the_trailing_eps_ends_a_quarter_before_the_one_in_progress(quarter_end, expected):
    assert trailing_eps_end(None, quarter_end) == expected


def test_the_last_balance_sheet_dates_the_eps_of_a_half_yearly_reporter():
    """Hermès, 2026-12-22: 0q ends in December, the trailing EPS in June."""
    assert trailing_eps_end(date(2026, 6, 30), date(2026, 12, 31)) == date(2026, 6, 30)


@pytest.mark.parametrize(
    "eps_end, expected",
    [
        (date(2025, 12, 31), Decimal(0)),
        (date(2026, 12, 31), Decimal(1)),
        (date(2026, 9, 30), Decimal(273) / Decimal(365)),
        (date(2025, 9, 30), Decimal(0)),  # before the year
        (date(2027, 3, 31), Decimal(1)),  # Yahoo still gives the year before as 0y
    ],
)
def test_the_part_of_the_year_reported_stays_between_0_and_1(eps_end, expected):
    assert reported_part(eps_end, date(2026, 12, 31)) == expected


def test_the_part_is_unknown_without_a_date():
    assert reported_part(None, date(2026, 12, 31)) is None
    assert reported_part(date(2026, 9, 30), None) is None


class TestNextYearGrowth:
    def test_an_eps_of_the_last_fiscal_year_takes_the_growth_of_the_current_one(self):
        growth = next_year_growth(G0, G1, Decimal(0))

        assert growth is not None and growth.warning is None
        assert growth.value == pytest.approx(G0)

    def test_an_eps_of_the_whole_current_year_takes_the_growth_of_the_next_one(self):
        growth = next_year_growth(G0, G1, Decimal(1))

        assert growth is not None
        assert growth.value == pytest.approx(G1)

    def test_in_between_it_follows_the_path_of_the_analysts(self):
        # Last fiscal year 1.00, current one 0.80, next one 0.88; half the year reported:
        # 0.90 over the last twelve months, 0.84 over the next twelve.
        growth = next_year_growth(Decimal("-0.20"), Decimal("0.10"), Decimal("0.5"))

        assert growth is not None
        assert growth.value == pytest.approx(Decimal("0.84") / Decimal("0.90") - 1)

    def test_without_dates_the_next_year_is_used_so_that_nothing_counts_twice(self):
        growth = next_year_growth(G0, G1, None)

        assert growth is not None and growth.value == G1
        assert "Dates of the analyst estimates unknown" in (growth.warning or "")

    def test_without_dates_nor_next_year_the_current_one_is_used_and_said(self):
        growth = next_year_growth(G0, None, None)

        assert growth is not None and growth.value == G0
        assert "may already be in the trailing EPS" in (growth.warning or "")

    def test_without_next_year_its_eps_is_taken_as_unchanged(self):
        growth = next_year_growth(Decimal("-0.20"), None, Decimal("0.5"))

        assert growth is not None
        assert growth.value == pytest.approx(Decimal("0.80") / Decimal("0.90") - 1)
        assert "No analyst growth for the next fiscal year" in (growth.warning or "")

    @pytest.mark.parametrize("part", [Decimal(0), Decimal("0.75"), Decimal(1), None])
    def test_an_expected_loss_is_said_and_its_rebound_is_never_used(self, part):
        """The next year is measured from the loss: +40 % of it is no growth of a profit."""
        growth = next_year_growth(Decimal("-1.5"), Decimal("0.40"), part)

        assert growth is not None and growth.value == Decimal(-1)
        assert "expect no profit this fiscal year" in (growth.warning or "")

    @pytest.mark.parametrize("current_year", [Decimal("0.60"), None])
    def test_a_loss_is_read_on_the_expected_eps(self, current_year):
        """From -1.00 to -0.40 Yahoo gives +60 %: a smaller loss, not a higher profit."""
        growth = next_year_growth(
            current_year, Decimal("2"), Decimal("0.5"), current_eps=Decimal("-0.40")
        )

        assert growth is not None and growth.value == Decimal(-1)
        assert "expect no profit this fiscal year" in (growth.warning or "")

    @pytest.mark.parametrize("next_year, expected", [(Decimal("0.25"), "0.25"), (None, "0")])
    def test_after_a_loss_only_the_next_year_counts(self, next_year, expected):
        # FRVIA: -0.39, then 0.875 expected, which Yahoo gives as +322.7 %.
        growth = next_year_growth(
            Decimal("3.227"),
            next_year,
            Decimal("0.5"),
            current_eps=Decimal("0.875"),
            last_year_was_a_loss=True,
        )

        assert growth is not None and growth.value == Decimal(expected)
        assert "last fiscal year was a loss" in (growth.warning or "")

    def test_a_published_loss_the_analysts_adjust_into_a_profit_keeps_their_path(self):
        usual = next_year_growth(G0, G1, Decimal("0.5"))

        assert next_year_growth(G0, G1, Decimal("0.5"), last_year_was_a_loss=True) == usual

    def test_only_the_next_year(self):
        growth = next_year_growth(None, G1, Decimal("0.5"))

        assert growth is not None and growth.value == G1

    def test_no_estimate(self):
        assert next_year_growth(None, None, Decimal("0.5")) is None
