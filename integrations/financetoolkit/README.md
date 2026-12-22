# FinanceToolkit from your Fonrex instance

[FinanceToolkit](https://github.com/JerBouma/FinanceToolkit) computes ratios, models and
scores from statements and daily prices. It usually downloads them from Financial Modeling
Prep or Yahoo Finance. This helper gives it your instance's data instead: the statements
Fonrex has checked (the SEC or ESEF filing first, then Yahoo for the same year and
currency) and your stored prices.

It runs in a notebook, wherever FinanceToolkit runs. It reads the HTTP API of your
instance with a read-only key and calls only routes that write nothing: it never ingests
prices nor asks a provider. Neither the helper nor
FinanceToolkit is in the API image: FinanceToolkit is not a dependency of Fonrex, and
`.dockerignore` leaves this folder out.

## Set-up

In the notebook's environment:

```bash
pip install financetoolkit httpx pandas
```

Copy [`fonrex_financetoolkit.py`](fonrex_financetoolkit.py) next to the notebook. It needs
pandas only, and you pass it the HTTP client. Then create a read-only key on the instance
(`FONREX_READ_ONLY_API_KEYS` in `.env`): it can read every route the helper calls, and
it cannot clear the cache, clean the database or ingest through a `POST`.

The helper reads the prices already stored and fetches none. Ingest the daily prices of
each listing beforehand with a full-access key (`currency`, `exchange` and `isin` choose
the listing, as in `listings`):

```bash
curl -X POST -H "Authorization: Bearer <full-access key>" \
  "http://localhost:8000/historical/ingest?ticker=AAPL&resolution=1D"
```

Prices stored by a version of Fonrex older than the dividends per share have none. The
next ingestion of the listing fetches its whole history again, with them.

## Use

```python
import httpx
from financetoolkit import Toolkit
from fonrex_financetoolkit import fetch_inputs

headers = {"Authorization": "Bearer <read-only key>"}
with httpx.Client(base_url="http://localhost:8000", headers=headers, timeout=60) as client:
    inputs = fetch_inputs(client, ["AAPL", "MSFT"], years=10)

for warning in inputs.warnings:
    print(warning)

toolkit = Toolkit(**inputs.toolkit_kwargs())
toolkit.ratios.collect_profitability_ratios()
toolkit.models.get_piotroski_score()
```

`listings` chooses one listing of a ticker shared by several, as the routes of Fonrex do:
`fetch_inputs(client, ["AIR"], listings={"AIR": {"exchange": "XPAR"}})`.

Read `inputs.warnings` before using the figures. They tell you:

- which lines Fonrex derived rather than read from a filing (for example the income
  before tax, the total debt or the total liabilities);
- which lines were read from another concept than the year before;
- whether the statements change currency over the years;
- whether the company is a bank or an insurer;
- whether the listing and the statements are in two currencies;
- on which days the dividend per share is unknown.

## What the helper reads

| Route | What for |
| --- | --- |
| `GET /statements/{ticker}?years=…` | The annual lines the ratios and scores of Fonrex read, each with its source |
| `GET /ticker/{symbol}/history?interval=1D` | The daily prices stored for the listing. It only reads, unlike `GET /eod/{ticker}`, which ingests a listing it holds nothing of (a write and a provider request, even with a read-only key) |

## Conventions

- **Names.** Each line is written under FinanceToolkit's normalized names (for example
  `total_equity` becomes both `Total Shareholder Equity` and `Total Equity`), so no
  `format_location` is needed. The full map is `LINE_NAMES` in the helper.
- **Signs.** Capital expenditure, dividends paid and shares repurchased are negative, as
  in the statements FinanceToolkit downloads (outflows negative). Interest expense and
  D&A stay positive. Fonrex itself serves them all as positive amounts; a net
  inflow (negative in Fonrex) is written positive.
- **Computed lines.** FinanceToolkit also reads cost of goods sold, EBIT, EBITDA, free
  cash flow, net debt, cash and short-term investments, and goodwill and intangibles. The
  helper computes them the way Fonrex does, and only when every line they need is there.
  A line Fonrex does not have is left out, never set to zero. Two exceptions, both
  conventions of Fonrex's own ratios: short-term investments that are not published count
  as zero in the net debt, and the preferred stock and minority interests (below).
- **Preferred stock and minority interests.** Fonrex reads no preferred stock line, and
  its own enterprise value and price to book leave it out; its enterprise value adds the
  minority interests only when they are published. FinanceToolkit computes neither
  without these lines, so the helper writes `Preferred Stock`, and `Minority Interest`
  when Fonrex has no figure, as 0; `warnings` names the years. Its P/B, book value per
  share and enterprise value ratios then follow Fonrex's convention (on 2026-12-06,
  Apple's enterprise value of 2025 was 4,115 billion dollars in FinanceToolkit, its price
  to book 55.3). For an issuer with preferred shares, or minority interests it does not
  publish, those figures are off by them.
- **Periods.** The columns are the fiscal year ends. FinanceToolkit labels each one with
  the calendar year most of the fiscal year falls in, and values its market ratios at the
  price of that calendar year end. Fonrex uses the price of the fiscal year end, so for an
  issuer whose fiscal year does not end in December, the valuation ratios of the two
  differ.
- **Currencies.** Prices quoted in pence (`GBX`), `ZAC` or `ILA` are divided into the
  major unit. Prices and statements in two currencies are not converted: FinanceToolkit's
  valuation ratios would mix them, and a warning says so.
- **Dividends.** The `Dividends` column of the prices is the dividend per share of each
  ex-date, before tax, in the unit of the prices (pence divided into pounds). A day whose
  dividend Fonrex does not know (a bar from TradingView, prices stored before Fonrex kept
  the dividends) is NaN, but FinanceToolkit adds it up as 0: the yield of that year is then
  too low, or 0, and `warnings` names the days. When no ticker has any known dividend, the
  helper leaves the column out, and FinanceToolkit gives no dividend yield.
- **A ticker the instance has nothing of.** `fetch_inputs` leaves out a ticker the
  instance holds no statements of (`/statements` answers 404), and gives empty prices
  (NaN) to one it holds no prices of (none ingested yet); `warnings` says which. Empty prices rather than
  none: FinanceToolkit computes the market ratios of no ticker when one ticker is missing
  from the prices, and downloads the prices of every ticker from Yahoo when it is given
  none. Any other error of the instance is raised.
- **Fiscal years ending on other dates.** In a basket of issuers whose fiscal years end on
  different dates, FinanceToolkit combines the columns that fall in one calendar year.
- **The start date.** FinanceToolkit keeps the last five years by default.
  `toolkit_kwargs()` sets `start_date` to the start of the earliest fiscal year read.

## What still reaches the network

`toolkit_kwargs()` passes `api_key=""`, `use_cached_data=False` and
`benchmark_ticker=None`. FinanceToolkit then has no Financial Modeling Prep plan, writes no
cache and downloads no benchmark, and creating the `Toolkit` asks nothing.

But the first figure that reads the prices (a market capitalization, a P/E, an Altman Z,
a solvency ratio, a risk or performance figure) makes FinanceToolkit download the US
Treasury yields from Yahoo Finance (`^IRX`, `^FVX`, `^TNX`, `^TYX`), even with the prices
supplied: it computes the excess returns of the prices it is given. Without network
access, that download fails, FinanceToolkit logs it and goes on: the market figures are
still computed, but the Sharpe ratio and the other figures on a risk-free rate are not
(its message then says `'Adj Close' is missing`, which is not the cause). Whatever the
listing's currency, the rate is the US one: `GET /risk/{ticker}` of your instance gives a
Sharpe ratio on the short-term rate of the listing's own currency.

## What FinanceToolkit cannot compute from these statements

Fonrex reads some lines but not every line FinanceToolkit asks for. FinanceToolkit then
logs that the line is missing and gives no figure, rather than a wrong one:

| FinanceToolkit figure | Line it needs | From Fonrex |
| --- | --- | --- |
| Piotroski F-score | `Common Stock Issued` | `GET /scores/{ticker}` (share criterion on the share count) |
| Buyback yield, shareholder yield | `Common Stock Issued` | — |
| Return on tangible assets, asset coverage | `Goodwill` (when the company publishes none) | — |
| Cash tax rate, interest paid ratios, funds from operations to debt, operating profitability | `Income Taxes Paid`, `Interest Paid`, `Stock Based Compensation`, `Deferred Tax Liabilities`, `Prepaids` | — |

`collect_valuation_ratios()` still fails as a whole (`'Series' object has no attribute
'columns'`, FinanceToolkit 2.3.4): its shareholder yield needs a buyback yield, which needs
`Common Stock Issued`. Fonrex reads no such line and the helper does not make one up. Call
the ratios one by one (`toolkit.ratios.get_dividend_yield()`, `get_price_to_book_ratio()`,
`get_enterprise_value()`, `get_ev_to_ebitda_ratio()`, `get_price_to_earnings_ratio()`).

## Differences from the figures of Fonrex

`GET /ratios/{ticker}` and `GET /scores/{ticker}` compute from the same lines. The
differences come from FinanceToolkit's own conventions, not from the data:

- the share price of the calendar year end;
- the dividend yield: the dividends per share of the calendar year over the price of its
  end, where `GET /ratios/{ticker}` divides the dividends paid in the fiscal year (cash flow
  statement) by the market capitalization;
- net debt, from which Fonrex also subtracts the short-term investments;
- Piotroski's share criterion;
- Ohlson's size term, which Fonrex measures in US dollars deflated by the US GNP
  price-level index.

On the same statements, the shared figures match within 1e-12
(`tests/test_ratios_reference.py`).

Read on 2026-12-06 from an instance, with FinanceToolkit 2.3.4: Apple's net margin, ROE,
ROA, current ratio and debt to equity of fiscal years 2024 to 2026 were those of
`GET /ratios/AAPL`; its P/E differed by the price date (34.22 at the fiscal year end of
2025, 36.42 at the calendar year end). A year not over takes the last price stored.

Read on 2026-12-22 from an instance, with FinanceToolkit 2.3.4: Apple's dividends per share
added up to 0.99 dollar in 2024 and 1.03 in 2025, a dividend yield of 0.40 % and 0.38 %.
