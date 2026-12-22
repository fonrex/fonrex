"""FinanceToolkit fed from a Fonrex instance, through its HTTP API.

A notebook is not on the server: it reads the API of the instance with a read-only key,
never its database, and calls only routes that write nothing. This file needs pandas only, and runs outside the API image (it is
left out by ``.dockerignore``): copy it next to the notebook, or import it from a clone.
FinanceToolkit is not a dependency of Fonrex; install it where the notebook runs. The
caller passes the HTTP client of the instance (an ``httpx`` client with the key in its
headers): ``README.md`` of this folder shows the whole use.

What it reads:

* ``GET /statements/{ticker}``: the annual lines the ratios and scores of Fonrex read
  (the SEC or ESEF filing first, then Yahoo for the same year and currency), payments as
  positive amounts. They are written under FinanceToolkit's normalized names
  (``LINE_NAMES``), so that no ``format_location`` is needed.
* ``GET /ticker/{symbol}/history``: the daily prices stored for the listing. This route
  only reads, unlike ``GET /eod``, which ingests a listing it holds nothing of and so
  writes to the database and asks a provider, even with a read-only key. Prices not
  stored yet are ingested beforehand with ``POST /historical/ingest`` and a full-access
  key.

A ticker the instance holds no statements of is left out of the inputs; one it holds no
prices of gets empty prices (NaN), since FinanceToolkit computes the market ratios of no
ticker if one is missing and downloads every ticker's prices if it is given none.
``warnings`` says why. Any other error of the instance is raised.

Conventions:

* **Signs.** Capital expenditure, dividends paid and shares repurchased are written as
  negative amounts, as in the statements FinanceToolkit downloads itself (outflows
  negative; a net inflow, negative in Fonrex, is positive); interest expense and D&A
  stay positive.
* **Computed lines.** Cost of goods sold (revenue − gross profit), EBIT (operating
  income), EBITDA (operating income + D&A), free cash flow (operating cash flow −
  capex), net debt (total debt − cash − short-term investments), cash and short-term
  investments, goodwill and intangibles: computed the way Fonrex computes them, and only
  from lines that are all there. A line Fonrex does not publish is absent, never zero,
  with one exception below.
* **Preferred stock and minority interests.** Fonrex reads no preferred stock line, and
  its own enterprise value and price to book leave it out; its enterprise value adds the
  minority interests only when they are published. FinanceToolkit computes neither
  without the lines: they are written as 0 when Fonrex has no figure (``ASSUMED_ZERO``),
  so that its P/B, book value per share and enterprise value ratios follow the convention
  of Fonrex, and ``warnings`` names the years. For an issuer with preferred shares or
  minority interests not published, those figures are understated or overstated.
* **Periods.** The columns are the fiscal year ends (``"2025-09-27"``): FinanceToolkit
  labels each with the calendar year most of the fiscal year falls in.
* **Currencies.** Prices of a listing quoted in a minor unit (pence ``GBX``, ``ZAC``,
  ``ILA``) are divided into the major unit. When the listing and the statements are in
  two currencies (a US listing of a foreign issuer), nothing is converted: the valuation
  ratios of FinanceToolkit would mix both, and ``warnings`` says so.
* **Dividends.** The dividend per share of each ex-date, in the unit of the prices. A day
  whose dividend Fonrex does not know stays NaN; FinanceToolkit counts it as 0 in its
  yearly sums, so ``warnings`` names those days, and the column is left out when no ticker
  has any known dividend.
* **No network in FinanceToolkit's set-up.** ``toolkit_kwargs()`` passes ``api_key=""``,
  ``use_cached_data=False`` and ``benchmark_ticker=None``. A model that needs a
  risk-free rate (Sharpe, CAPM, WACC) still asks the US Treasury rates through Yahoo
  Finance; ``GET /risk/{ticker}`` gives a Sharpe ratio on the rate of the listing's
  currency.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Protocol
from urllib.parse import quote

import pandas as pd

#: A currency quoted in its minor unit: its major unit and how many minor units make one
#: (``valuation/currency.py`` of Fonrex, kept equal by a test).
MINOR_UNITS: dict[str, tuple[str, int]] = {
    "GBX": ("GBP", 100),
    "ZAC": ("ZAR", 100),
    "ILA": ("ILS", 100),
}

#: The statements of FinanceToolkit, each line of Fonrex under its normalized names.
LINE_NAMES: dict[str, dict[str, tuple[str, ...]]] = {
    "income": {
        "revenue": ("Revenue",),
        "gross_profit": ("Gross Profit",),
        "operating_income": ("Operating Income", "EBIT"),
        "net_income": ("Net Income",),
        "income_before_tax": ("Income Before Tax",),
        "tax_provision": ("Income Tax Expense",),
        "interest_expense": ("Interest Expense",),
        "sga_expense": ("Selling, General and Administrative Expenses",),
        "rd_expense": ("Research and Development Expenses",),
        "depreciation_amortization": ("Depreciation and Amortization",),
        "eps_basic": ("EPS",),
        "eps_diluted": ("EPS Diluted",),
        "shares_basic": ("Weighted Average Shares",),
        "shares_diluted": ("Weighted Average Shares Diluted",),
    },
    "balance": {
        "cash_and_equivalents": ("Cash and Cash Equivalents",),
        "short_term_investments": ("Short Term Investments",),
        "accounts_receivable": ("Accounts Receivable", "Net Receivables"),
        "inventory": ("Inventory",),
        "total_current_assets": ("Total Current Assets",),
        "ppe_net": ("Property, Plant and Equipment",),
        "goodwill": ("Goodwill",),
        "intangible_assets": ("Intangible Assets",),
        "total_assets": ("Total Assets",),
        "accounts_payable": ("Accounts Payable",),
        "total_current_liabilities": ("Total Current Liabilities",),
        "long_term_debt": ("Long Term Debt",),
        "total_debt": ("Total Debt",),
        "total_liabilities": ("Total Liabilities",),
        "retained_earnings": ("Retained Earnings",),
        "total_equity": ("Total Shareholder Equity", "Total Equity"),
        "minority_interest": ("Minority Interest",),
    },
    "cash": {
        "net_income": ("Net Income",),
        "depreciation_amortization": ("Depreciation and Amortization",),
        "operating_cashflow": ("Cash Flow from Operations", "Operating Cash Flow"),
        "investing_cashflow": ("Cash Flow from Investing",),
        "financing_cashflow": ("Cash Flow from Financing",),
        "capex": ("Capital Expenditure", "Property, Plant and Equipment"),
        "dividends_paid": ("Dividends Paid",),
        "stock_repurchases": ("Common Stock Purchased",),
    },
}

#: Balance sheet lines written as 0 when Fonrex has no figure: the convention of its own
#: enterprise value and price to book, without which FinanceToolkit computes neither.
ASSUMED_ZERO: tuple[str, ...] = ("Preferred Stock", "Minority Interest")

#: Outflows, positive in Fonrex, negative in FinanceToolkit's statements (a net inflow,
#: negative in Fonrex, is positive there).
OUTFLOWS = frozenset({"capex", "dividends_paid", "stock_repurchases"})

PRICE_FIELDS = ("Open", "High", "Low", "Close", "Adj Close")

#: The columns of FinanceToolkit's prices, each from a field of a stored bar.
HISTORY_COLUMNS = {
    "Open": "open",
    "High": "high",
    "Low": "low",
    "Close": "close",
    "Adj Close": "adj_close",
    "Volume": "volume",
    "Dividends": "dividend",
}

#: The columns in the unit of the prices, divided with them when it is a minor one.
MONEY_FIELDS = (*PRICE_FIELDS, "Dividends")


class JsonClient(Protocol):
    """An HTTP client of the instance: an ``httpx`` client with its base URL and key."""

    def get(self, url: str, *, params: Mapping[str, Any] | None = None) -> Any: ...


@dataclass
class ToolkitInputs:
    """What ``Toolkit`` is given: the statements and prices of each ticker."""

    tickers: list[str]
    historical: pd.DataFrame
    balance: pd.DataFrame
    income: pd.DataFrame
    cash: pd.DataFrame
    start_date: str | None
    warnings: list[str] = field(default_factory=list)

    def toolkit_kwargs(self) -> dict[str, Any]:
        """The arguments of ``Toolkit``: these frames, and no download set up."""
        kwargs: dict[str, Any] = {
            "tickers": self.tickers,
            "historical": self.historical,
            "balance": self.balance,
            "income": self.income,
            "cash": self.cash,
            "api_key": "",
            "use_cached_data": False,
            "benchmark_ticker": None,
        }
        if self.start_date is not None:
            # FinanceToolkit keeps five years by default: every year read is wanted.
            kwargs["start_date"] = self.start_date
        return kwargs


def _value(lines: Mapping[str, Any], name: str) -> float | None:
    line = lines.get(name)
    return float(line["value"]) if line is not None else None


def _computed(lines: Mapping[str, Any]) -> dict[str, dict[str, float]]:
    """The lines FinanceToolkit reads that Fonrex computes, from lines all published."""

    def given(*names: str) -> list[float] | None:
        values = [_value(lines, name) for name in names]
        return None if any(value is None for value in values) else values  # type: ignore[return-value]

    income: dict[str, float] = {}
    balance: dict[str, float] = {}
    cash: dict[str, float] = {}
    if (found := given("revenue", "gross_profit")) is not None:
        income["Cost of Goods Sold"] = found[0] - found[1]
    if (found := given("operating_income", "depreciation_amortization")) is not None:
        income["EBITDA"] = found[0] + found[1]
    if (found := given("operating_cashflow", "capex")) is not None:
        cash["Free Cash Flow"] = found[0] - found[1]
    if (found := given("cash_and_equivalents", "short_term_investments")) is not None:
        balance["Cash and Short Term Investments"] = found[0] + found[1]
    if (found := given("goodwill", "intangible_assets")) is not None:
        balance["Goodwill and Intangible Assets"] = found[0] + found[1]
    if (found := given("total_debt", "cash_and_equivalents")) is not None:
        # Short-term investments not published count as zero, as in the ratios of Fonrex.
        balance["Net Debt"] = found[0] - found[1] - (_value(lines, "short_term_investments") or 0.0)
    return {"income": income, "balance": balance, "cash": cash}


def statement_frames(
    ticker: str, answer: Mapping[str, Any]
) -> tuple[dict[str, pd.DataFrame], list[str]]:
    """The three statements of one ticker from its ``GET /statements`` answer: lines in
    rows, fiscal year ends in columns; and what the reader must know."""
    warnings = [f"{ticker}: {text}" for text in answer.get("warnings", [])]
    columns: dict[str, dict[str, dict[str, float]]] = {name: {} for name in LINE_NAMES}
    currencies = {year["currency"] for year in answer["years"]}
    if len(currencies) > 1:
        warnings.append(
            f"{ticker}: statements in several currencies ({', '.join(sorted(currencies))}): "
            "FinanceToolkit compares the years as they are"
        )
    if answer.get("financial_company"):
        warnings.append(
            f"{ticker}: a bank or an insurer: the liquidity ratios and the distress scores "
            "do not describe it"
        )
    assumed: dict[str, list[str]] = {}
    for year in answer["years"]:
        period = str(year["period_end"])
        lines = year["lines"]
        for statement, names in LINE_NAMES.items():
            column = columns[statement].setdefault(period, {})
            for line, labels in names.items():
                value = _value(lines, line)
                if value is None:
                    continue
                for label in labels:
                    # Turned around, not made negative: a net inflow keeps its sign.
                    column[label] = -value if line in OUTFLOWS else value
        for statement, values in _computed(lines).items():
            columns[statement][period].update(values)
        for label in ASSUMED_ZERO:
            if label not in columns["balance"][period]:
                columns["balance"][period][label] = 0.0
                assumed.setdefault(label, []).append(period)
        derived = sorted(name for name, line in lines.items() if line.get("derived"))
        if derived:
            warnings.append(f"{ticker} {period}: derived by Fonrex: {', '.join(derived)}")
        for name, change in year.get("concept_changes", {}).items():
            warnings.append(
                f"{ticker} {period}: {name} read from {change.get('current')} "
                f"instead of {change.get('previous')} the year before"
            )
    for label, periods in assumed.items():
        warnings.append(
            f"{ticker}: {label} written as 0 for {', '.join(periods)}, as in the enterprise "
            "value and price to book of Fonrex, which has no figure for it"
        )
    frames = {
        statement: pd.DataFrame(by_period, dtype="float64")
        for statement, by_period in columns.items()
    }
    return frames, warnings


def price_frame(
    ticker: str, answer: Mapping[str, Any], statements_currency: str | None = None
) -> tuple[pd.DataFrame, list[str]]:
    """The daily prices of one ticker from its ``GET /ticker/{symbol}/history`` answer, in
    the major unit of the listing's currency; and what the reader must know.

    A price not stored stays NaN, never 0, and so does an unknown dividend; an adjusted
    close not stored is the close."""
    warnings: list[str] = []
    bars = pd.DataFrame(answer["data"])
    if bars.empty:
        return bars, [
            f"{ticker}: no daily prices stored: ingest them with POST /historical/ingest "
            "and a full-access key"
        ]
    # A bar is stored at midnight UTC of its session date: that date is the day.
    days = (
        pd.to_datetime(bars["time"], utc=True, format="ISO8601").dt.tz_localize(None).dt.normalize()
    )
    frame = pd.DataFrame(
        {
            field: pd.to_numeric(bars.get(column), errors="coerce")
            for field, column in HISTORY_COLUMNS.items()
        }
    ).astype("float64")
    frame["Adj Close"] = frame["Adj Close"].fillna(frame["Close"])
    frame.index = pd.DatetimeIndex(days, name="Date")
    frame = frame.sort_index()
    listing = answer.get("listing") or {}
    currency = (listing.get("currency") or "").strip()
    code = "GBX" if currency == "GBp" else currency.upper()
    if code in MINOR_UNITS:
        major, factor = MINOR_UNITS[code]
        frame[list(MONEY_FIELDS)] = frame[list(MONEY_FIELDS)] / factor
        warnings.append(f"{ticker}: prices in {code} divided by {factor} into {major}")
        code = major
    if statements_currency and code and code != statements_currency.upper():
        warnings.append(
            f"{ticker}: prices in {code}, statements in {statements_currency}: the "
            "valuation ratios of FinanceToolkit would mix both currencies"
        )
    return frame, warnings


def _start_date(answers: Iterable[Mapping[str, Any]]) -> str | None:
    ends = [
        date.fromisoformat(str(year["period_end"]))
        for answer in answers
        for year in answer["years"]
    ]
    if not ends:
        return None
    # The first day of the earliest fiscal year read.
    return (min(ends) - timedelta(days=365)).isoformat()


def _without_prices(
    histories: Mapping[str, pd.DataFrame], answers: Iterable[Mapping[str, Any]]
) -> pd.DatetimeIndex:
    """The dates of the empty prices of a ticker without any: those of the other tickers,
    or the fiscal year ends when no ticker has prices."""
    if histories:
        return pd.DatetimeIndex(sorted(set().union(*(frame.index for frame in histories.values()))))
    ends = {str(year["period_end"]) for answer in answers for year in answer["years"]}
    return pd.DatetimeIndex(sorted(pd.Timestamp(end) for end in ends), name="Date")


def _dividend_warnings(histories: Mapping[str, pd.DataFrame]) -> list[str]:
    """Drops the dividends when no ticker has any known one, else names the days unknown.

    FinanceToolkit adds the dividends of a year with NaN counted as 0: unknown dividends
    would give a yield of 0. Without the column it gives no yield at all. The column is
    one for every ticker, so it stays as soon as one of them has its dividends."""
    unknown = {
        ticker: frame.index[frame["Dividends"].isna()]
        for ticker, frame in histories.items()
        if frame["Dividends"].isna().any()
    }
    ingest = "ingest the prices again with POST /historical/ingest and a full-access key"
    if histories and all(frame["Dividends"].isna().all() for frame in histories.values()):
        for frame in histories.values():
            del frame["Dividends"]
        return [f"{', '.join(histories)}: dividends per share unknown, no dividend yield: {ingest}"]
    return [
        f"{ticker}: dividends per share unknown on {len(days)} day(s) from {days[0]:%Y-%m-%d} "
        f"to {days[-1]:%Y-%m-%d}: FinanceToolkit counts them as 0, so its dividend yield is "
        f"too low or 0 there: {ingest}"
        for ticker, days in unknown.items()
    ]


def toolkit_inputs(
    statements: Mapping[str, Mapping[str, Any]],
    prices: Mapping[str, Mapping[str, Any]],
    warnings: Iterable[str] = (),
) -> ToolkitInputs:
    """The inputs of ``Toolkit`` from the ``GET /statements`` and
    ``GET /ticker/{symbol}/history`` answers of each ticker; ``warnings`` are put first in those of the inputs.

    A ticker without prices gets empty ones (NaN): FinanceToolkit would compute the market
    ratios of no ticker if one were missing, and would download the prices of every ticker
    if none were given."""
    tickers = list(statements)
    notes_of_inputs = list(warnings)
    if not tickers:
        raise ValueError(
            "No ticker with statements: " + ("; ".join(notes_of_inputs) or "none asked")
        )
    by_statement: dict[str, dict[str, pd.DataFrame]] = {name: {} for name in LINE_NAMES}
    histories: dict[str, pd.DataFrame] = {}
    for ticker in tickers:
        frames, notes = statement_frames(ticker, statements[ticker])
        notes_of_inputs.extend(notes)
        for name, frame in frames.items():
            by_statement[name][ticker] = frame
        years = statements[ticker]["years"]
        currency = years[0]["currency"] if years else None
        if ticker in prices:
            history, notes = price_frame(ticker, prices[ticker], currency)
            notes_of_inputs.extend(notes)
            if not history.empty:
                histories[ticker] = history
        else:
            notes_of_inputs.append(f"{ticker}: no daily prices read")
    notes_of_inputs.extend(_dividend_warnings(histories))
    missing = [ticker for ticker in tickers if ticker not in histories]
    if missing:
        index = _without_prices(histories, statements.values())
        # The same columns for every ticker: FinanceToolkit gives no dividend yield to any
        # when one of them has no dividends column.
        columns = [*PRICE_FIELDS, "Volume"]
        if any("Dividends" in frame for frame in histories.values()):
            columns.append("Dividends")
        for ticker in missing:
            histories[ticker] = pd.DataFrame(float("nan"), index=index, columns=columns)
        notes_of_inputs.append(
            f"{', '.join(missing)}: prices left empty, so that FinanceToolkit downloads none: "
            "no market ratio for " + ("it" if len(missing) == 1 else "them")
        )
    historical = (
        pd.concat(histories, axis=1, sort=True).swaplevel(0, 1, axis=1).sort_index(axis=1)
        if any(not frame.empty for frame in histories.values())
        else pd.DataFrame()
    )
    return ToolkitInputs(
        tickers=tickers,
        historical=historical,
        balance=pd.concat(by_statement["balance"]),
        income=pd.concat(by_statement["income"]),
        cash=pd.concat(by_statement["cash"]),
        start_date=_start_date(statements.values()),
        warnings=notes_of_inputs,
    )


def _json(client: JsonClient, url: str, params: Mapping[str, Any]) -> tuple[Any, str]:
    """The answer of the instance; or ``None`` and why, when it has nothing for the ticker
    (404). Any other error is raised."""
    response = client.get(url, params=params)
    if response.status_code != 404:
        response.raise_for_status()
        return response.json(), ""
    try:
        body = response.json()
    except ValueError:
        body = None
    reason = "not found"
    if isinstance(body, Mapping):
        reason = str(body.get("detail") or body.get("reason") or body.get("message") or reason)
    return None, reason


def fetch_inputs(
    client: JsonClient,
    tickers: Iterable[str],
    *,
    years: int = 10,
    listings: Mapping[str, Mapping[str, str]] | None = None,
) -> ToolkitInputs:
    """Reads the statements and the daily prices of each ticker from the instance.

    ``years`` (1 to 10) fiscal years of statements; ``listings`` chooses the listing of a
    ticker (``{"AIR": {"exchange": "XPAR"}}``: ``currency``, ``exchange``, ``isin``), as
    the routes of Fonrex do. A ticker the instance holds no statements of is left out, one
    it holds no prices of gets empty prices; ``warnings`` says why. Any other error of the
    instance is raised.
    """
    statements: dict[str, Any] = {}
    prices: dict[str, Any] = {}
    warnings: list[str] = []
    for ticker in tickers:
        chosen = dict((listings or {}).get(ticker, {}))
        path = quote(ticker, safe="")
        for url, params, answers, what in (
            (f"/statements/{path}", {"years": years, **chosen}, statements, "statements"),
            (f"/ticker/{path}/history", {"interval": "1D", **chosen}, prices, "daily prices"),
        ):
            answer, reason = _json(client, url, params)
            if answer is None:
                warnings.append(f"{ticker}: no {what}: {reason}")
                if answers is statements:
                    break
                continue
            answers[ticker] = answer
    return toolkit_inputs(statements, prices, warnings)
