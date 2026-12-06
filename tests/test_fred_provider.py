"""Series of FRED read as CSV (``financials/providers/fred.py``).

``tests/fixtures/fred/`` keeps rows of a real answer of FRED (see its README). No test
reaches FRED.
"""

from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from financials.providers.fred import (
    FRED_CSV_URL,
    GNP_DEFLATOR,
    FredCsvProvider,
    FredError,
    parse_fred_csv,
    series_params,
)
from financials.providers.oecd import ShortRate

FIXTURES = Path(__file__).parent / "fixtures" / "fred"
URL_PART = "fredgraph.csv"
HEADER = "observation_date," + GNP_DEFLATOR


def fixture(name: str) -> str:
    return (FIXTURES / name).read_bytes().decode("utf-8")


class TestRealAnswer:
    def test_the_years_of_the_answer(self):
        observations = parse_fred_csv(fixture("gnp_deflator_reduced.csv"), GNP_DEFLATOR)

        assert [item.period.year for item in observations] == [
            1929,
            1930,
            1931,
            1968,
            2023,
            2024,
            2025,
        ]
        assert observations[0] == ShortRate("USA", date(1929, 1, 1), Decimal("8.757"))
        assert observations[3] == ShortRate("USA", date(1968, 1, 1), Decimal("18.246"))
        assert observations[-1] == ShortRate("USA", date(2025, 1, 1), Decimal("128.801"))


class TestWholeSeries:
    """The whole answer of FRED, captured on 2026-12-05 (``gnp_deflator.csv``)."""

    def test_every_year_from_1929_to_2025(self):
        observations = parse_fred_csv(fixture("gnp_deflator.csv"), GNP_DEFLATOR)

        years = [item.period.year for item in observations]
        assert years == list(range(1929, 2026))
        assert {item.area for item in observations} == {"USA"}
        assert all(item.period.month == 1 and item.period.day == 1 for item in observations)

    def test_the_base_years(self):
        by_year = {
            item.period.year: item.value
            for item in parse_fred_csv(fixture("gnp_deflator.csv"), GNP_DEFLATOR)
        }
        assert by_year[2017] == Decimal("100.000")  # the base of FRED
        assert by_year[1968] == Decimal("18.246")  # the base of Ohlson
        assert by_year[1933] == Decimal("6.500")  # a price level can fall: no check of order

    def test_the_reduced_rows_are_those_of_the_whole_answer(self):
        whole = {
            item.period: item for item in parse_fred_csv(fixture("gnp_deflator.csv"), GNP_DEFLATOR)
        }
        for item in parse_fred_csv(fixture("gnp_deflator_reduced.csv"), GNP_DEFLATOR):
            assert whole[item.period] == item


class TestAnswersThatCannotBeRead:
    @pytest.mark.parametrize(
        ("text", "message"),
        [
            ("", "not the CSV of A001RD3A086NBEA"),
            ("observation_date,GNPDEF\n2025-01-01,129.3", "not the CSV of A001RD3A086NBEA"),
            ("<html><title>Error</title></html>", "not the CSV"),
            (HEADER + "\n2025-01-01,128.8,1", "3 cells for 2 columns"),
            (HEADER + "\n01/01/2025,128.8", "'01/01/2025' is not a day"),
            (HEADER + "\n2025-01-01,n/a", "'n/a' is not a number"),
            (HEADER + "\n2025-01-01,-3", "'-3' is not an index"),
            (HEADER + "\n2025-01-01,NaN", "'NaN' is not an index"),
            (HEADER + "\n2025-01-01,128.8\n2025-01-01,128.9", "2025-01-01 is given twice"),
            (HEADER + "\n2025-07-01,128.8", "2025-07-01 is not the first day of a year"),
            (HEADER + "\n2025-01-02,128.8", "2025-01-02 is not the first day of a year"),
        ],
    )
    def test_nothing_is_kept(self, text, message):
        with pytest.raises(FredError, match=message):
            parse_fred_csv(text, GNP_DEFLATOR)

    def test_a_value_fred_does_not_have_is_skipped_never_zero(self):
        text = "﻿" + HEADER + "\n\n2024-01-01,.\n2025-01-01,128.801\n"
        assert parse_fred_csv(text, GNP_DEFLATOR) == [
            ShortRate("USA", date(2025, 1, 1), Decimal("128.801"))
        ]

    def test_the_date_column_of_before_2025(self):
        text = "DATE," + GNP_DEFLATOR + "\n1968-01-01,18.246\n"
        assert parse_fred_csv(text, GNP_DEFLATOR)[0].value == Decimal("18.246")


class TestProvider:
    async def test_the_years_from_a_day(self, fake_network):
        fake_network.get(URL_PART, httpx.Response(200, text=fixture("gnp_deflator_reduced.csv")))

        observations = await FredCsvProvider().gnp_deflator(date(1929, 6, 15))

        assert len(observations) == 7
        (url,) = fake_network.urls()
        assert url.startswith(FRED_CSV_URL + "?")
        query = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
        assert query == series_params(GNP_DEFLATOR, date(1929, 1, 1))
        assert query == {"id": GNP_DEFLATOR, "cosd": "1929-01-01"}

    async def test_no_answer(self, fake_network):
        fake_network.get(URL_PART, *(httpx.Response(503, text="busy") for _ in range(3)))
        assert await FredCsvProvider().gnp_deflator(date(2023, 1, 1)) is None

    async def test_an_error_page(self, fake_network):
        fake_network.get(URL_PART, httpx.Response(200, text="<html><title>Error</title></html>"))
        with pytest.raises(FredError, match="not the CSV"):
            await FredCsvProvider().gnp_deflator(date(2023, 1, 1))
