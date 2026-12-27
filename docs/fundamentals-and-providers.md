# Fundamentals Endpoints, Web Providers and Financial News

This document describes the `/fundamental`, `/fundamental/deep` and specialized endpoints, the parallel provider runner and scrapers (`financials/providers/`), and the multi-source news aggregation pipeline (`news/news_service.py`). See [ARCHITECTURE.md](../ARCHITECTURE.md) for the routes table and module map.

## Fundamentals and Specialized Endpoints

### `/fundamental` Endpoint

`GET /fundamental` accepts `ticker`, `isin`, `exchange`, `currency`, `provider` (one name, or several separated by commas, instead of all), `fmt` (`eodhd`, the default rendered document, or `raw`, the answers of the providers) and `nocache`. The complete answer is cached for one hour under `fundamental:{ticker}:{exchange}:{currency}:{fmt}:{providers}` — `providers` is `all` or the sorted list asked for, so the answer of one provider is never served to a request for all of them.

Simplified flow:

```mermaid
sequenceDiagram
    participant Client
    participant API as GetFundamentals (use case)
    participant DB as DatabaseService
    participant Sym as YahooSymbolResolver
    participant YF as Yahoo / yfinance
    participant Runner as FinancialProviderRunner
    participant P as Providers
    participant VL as ValidationLayer
    participant SEC as SEC EDGAR

    Client->>API: GET /fundamental?ticker=TSLA or ?isin=US88160R1014
    API->>DB: get_asset_context(ticker, isin, exchange, currency)
    DB-->>API: asset_profile + listing + mappings
    API->>Sym: Yahoo symbol verified for the listing
    Sym-->>API: symbol, or the reason why there is none
    opt Symbol verified, or ticker outside the catalogue
        API->>YF: profile enrichment with that symbol
        YF-->>API: compatible metadata
        API->>DB: update_asset_profile_from_metadata(), reloads the context
    end
    par Providers
        API->>Runner: run(ticker, isin, mappings, verified symbols)
        Runner->>P: async parallel calls
        P-->>Runner: metrics / URLs / identifiers
        Runner->>VL: validate_results(ticker, results)
        VL-->>Runner: filtered results (outliers → None)
        Runner-->>API: provider results + raw_providers
    and Insider transactions
        API->>SEC: Form 4 filings (15 seconds at most)
        SEC-->>API: transactions, or nothing
    end
    API->>DB: get_deep_fundamentals(asset_id)
    DB-->>API: stored statements, ratings, earnings
    API-->>Client: document rendered by FinancialsFormatter (fmt=eodhd) or raw results
```

The `FinancialProviderRunner` accepts an optional `validation_layer` parameter. When provided, the results of all providers are passed to `ValidationLayer.validate_results()` **after** the `asyncio.gather` and **before** returning to the caller. Invalidated values (out of range or consensus outliers) are reset to `None`, forcing the formatter to use the values of other providers.

The `FinancialProviderRunner` chooses the search term per provider in this order:

0. For Yahoo, the symbol verified for the listing (`historical/yahoo_symbols.py`): nothing derived from the ticker or the exchange replaces it. A listing of the catalogue without a verified symbol is **not** sent to Yahoo — its bare ticker may be another instrument (`SPFF` is a US fund on Yahoo) — and the Yahoo entry of the answer says why. The profile enrichment and `/fundamental/deep` follow the same rule. A ticker that is not in the catalogue is asked as typed.
1. For GoogleFinance and Gurufocus, the ticker built from the exchange of the profile (`EPA:AIR`, `AIR.PA`) when that exchange is known: it replaces a mapping. The same rule exists for Yahoo and only applies to a request that reaches it without a verified symbol.
2. Active `provider_url` mapping.
3. Active `provider_ticker` mapping.
4. The ISIN, for ZoneBourse, Investing, wallStreetJournal, Marketwatch, Fortuneo, BourseDirect, GoogleFinance, Boursorama, Gurufocus, InvestirLesEchos and MorningStar, when none of the above applied.
   A provider whose `get_financials` takes an `isin` argument (Investing, ZoneBourse, Boursorama) then receives the ticker as well — its default ticker, otherwise the requested one — with the ISIN (`get_financials("AIR.PA", isin="NL0000235190")`): it searches the ISIN and chooses the listing of the place named by the ticker suffix, instead of losing that suffix.
5. Specific provider default, for example the resolved ticker for MSN during an ISIN search.
6. Requested ticker.

The term that was used is reported per provider in `raw_providers`.

Providers are called in parallel with a timeout. An error or timeout on one provider does not block the other results. A scraped provider that answers with an ISIN other than the one of the instrument (a site searched by ticker may return a homonym) is reported as an error instead of being returned under the instrument's ISIN. The SEC lookup of insider transactions runs at the same time and never holds the answer more than 15 seconds. It is made for a share whose ISIN is American or whose listing is quoted in USD (Accenture has an Irish ISIN and files with the SEC), never for a fund, and for a ticker that is not in the catalogue only when it has no exchange suffix or the suffix `.US` or `.NAS`.

**Rendered document (`fmt=eodhd`, `financials/formatter.py`).** Each figure of `Highlights`, `Valuation`, `SharesStats`, `Technicals`, `SplitsDividends` and `AnalystRatings` is chosen in this order, and the choice is reported in the `Sources` section (`{"Highlights": {"PERatio": "YahooFinance", "PEGRatio": "database (2026-10-01)"}}`):

1. the Yahoo payload fetched for this request;
2. the figures stored in the database by the deep enrichment — an earlier Yahoo answer, reported as `database (date of the fetch)`; they answer when Yahoo is not asked (listing without a verified symbol) or lacks the figure, or when its figure was rejected by the `ValidationLayer`. The enrichment stores them unchecked, so they pass the same range and consensus checks before being served (`ValidationLayer.accepts_stored`): a rejected figure does not come back from the database, even when two sources disagree and both are rejected (the stored figure is still compared with the one removed);
3. for the trailing P/E, the earnings per share and the dividend yield, the scraped providers that publish the same quantity (GoogleFinance, Barrons, Marketwatch, wallStreetJournal, Investing); in `AnalystRatings`, the consensus label (`Rating`), the number of analysts (`AnalystCount`) and the `Sentiment` label displayed by Barrons and Marketwatch.

`General` takes the ISIN, the country and the CIK left empty by the instrument and Yahoo from the providers that answered without error — SECEdgar first, then the providers listed above, then the other providers called — and gives `IPODate` as a UTC date (`1980-12-12`). `Competitors` numbers the competitors listed by the scraped providers (Marketwatch). News articles are not part of this document: they are served by the `/news` routes.

Boursorama and ZoneBourse publish estimates for the current fiscal year, GoogleFinance publishes revenue and margins of the last quarter: these are other quantities and are never used as a fallback; they remain available with `fmt=raw`. The document holds ratios: a percentage published by a source (Yahoo `dividendYield`, the fields declared in `monitoring/units.py`) is converted. Zero is a value; only a missing figure (or NaN, infinity, a text where a number is expected) falls back to the next source.

**Numbers displayed on pages** are read by `financials/numbers.py` (`parse_number` for a cell, `find_number` for a sentence): sign (including the typographic minus and accounting parentheses), thousands separators (any kind of space, comma or dot according to the page), scales (`k`, `M`, `Md`, `B`, `T`), currencies. A text that is more than a number is not half read.

### `/fundamental/deep` Endpoint

`GET /fundamental/deep` (`ticker` or `isin`, `refresh`, `sections`) returns structured data read by `DatabaseService.get_deep_sections()`: the last highlights (`FundamentalsHighlights`), quarterly/annual financial statements (`FinancialStatement`), actual vs estimated EPS history (`EarningsHistory`), and consensus analyst ratings (`AnalystRatings`). `sections` is `all` or a list among `highlights`, `statements`, `earnings`, `ratings`. The answer is kept 24 hours in Redis under `deep:{asset_id}` (an instrument, not a ticker: `AIR` is AAR Corp and the catalogue ticker of Airbus), always with every section: a request receives the sections it asked for, whatever the request that filled the entry. `refresh=true` ignores the cached answer and fetches again. The figures are fetched from Yahoo with the symbol verified for the listing (`meta.symbol`); without one nothing is fetched and `meta.note` gives the reason — the answer is then what the database already held (`meta.source` is `database`) and is not cached. The enrichment it runs includes the profile step of `YFinanceEnricher`: a request that fetches from Yahoo also fills the blank profile fields of the instrument (sector, industry, summary, website…; existing values are kept), and the blank exchange and currency of the listing of the answer (`listing_id` of its profile), the one the symbol was resolved for. A ticker outside the catalogue, asked as typed, is verified for no listing: no listing id is passed and only a listing whose ticker is Yahoo's symbol can be filled. Metadata of another instrument (ISIN or quote type) is refused and reported as skipped in the log of the enrichment. `dividend_yield` is stored as a ratio. The statements store the lines of Yahoo that the ratios and scores read (`INCOME_MAPPING`, `BALANCE_MAPPING`, `CASHFLOW_MAPPING` of `financials/enrichment/yfinance_enricher.py`): the income before tax, the selling, general and administrative and the research and development expenses; the current assets and liabilities (none for a bank, `null`, never zero), the net PPE, the accounts payable and receivable, the inventory, the retained earnings, the long-term debt, the goodwill, the other intangible assets and the other short-term investments; the depreciation and amortization and the repurchases of shares (first line that has a value). The narrow line of each figure is read, never a wider one (`Payables`, `Receivables`, `Long Term Debt And Capital Lease Obligation`, `Goodwill And Other Intangible Assets`). The operating income is Yahoo's `Total Operating Income As Reported` and the capex its `Purchase Of PPE`, defined like the SEC and ESEF figures; Yahoo's adjusted `Operating Income` and its wider `Capital Expenditure` are never read, not even as a fallback, and the free cash flow stays Yahoo's own line ([data model](data-model.md)). Yahoo's signs are kept: repurchases, like the capex, are negative cash flows. When the cash is read from the line that includes the short-term investments, the short-term investments are left empty, so that a ratio adding both does not count them twice. `/fundamental/deep` answers kept in Redis before an instrument is enriched again keep the earlier lines until they expire (24 hours) or `refresh=true`.

### `/calendar` Endpoint

`GET /calendar` (`from`, `to`, `type`, `tickers`, `limit`) returns the ex-dividend and earnings dates of a window, the next 30 days by default, for the catalogue (one event per instrument, under its primary listing) or for the tickers asked (`database/event_calendar.py`). It reads the database only.

- **Freshness**: the dates are those of the last enrichment (`/fundamental/deep`, the import with enrichment); `read_at` of each event says when. An instrument never enriched has no event, and an instrument enriched before migration 035 has no earnings date until it is enriched again. An `/fundamental/deep` answer kept in Redis does not enrich: `refresh=true` does. Nothing refreshes the catalogue on a schedule.
- **Earnings**: Yahoo's `earningsTimestampStart` and `earningsTimestampEnd`, dated at the exchange (`financials/enrichment/event_dates.py`). `earningsTimestamp` is often the last report, not the next one (9 of 20 companies measured on 2026-12-27), and is never read. `estimated` is Yahoo's `isEarningsDateEstimate`. A report expected between two days counts as soon as one of them is in the window.
- **Dividends**: the last ex-date Yahoo gives, which is often past until the next one is declared. `pay_date` is left out when it is before the ex-date: Yahoo may keep the payment of an earlier dividend. `estimated` is `null`: Yahoo does not say it.
- **Unknown dates**: `missing` gives, for each ticker asked by name, the dates not known and why (`unknown_ticker`, `not_read`, `not_published`, `past`). Without `tickers`, it is empty.
- **Tickers**: `events` and `missing` name a listing by its own ticker (`AIR`), once even when several tickers of the request name it; `asked_as` gives those tickers (`["AIR", "AIR.PA"]`).

### The Quarters Yahoo Does Not Keep

`/fundamental/deep` is not an endpoint of this step: the quarters are written into the same
`financial_statements` table the enrichment fills, and the endpoint answers with them.

Yahoo hands over five or six quarters for a European paper and eight for a US one; stockanalysis.com publishes twenty in one plain table. Two modules share the work, on the same boundary as `financials/providers/esef.py` and `financials/esef_statements.py`:

- `financials/providers/stockanalysis.py` reads the page: the URL of an instrument, the parser and the guards that refuse a page it cannot trust. It is registered in `SPECIALIZED_PROVIDER_SPECS`, so `/health` reports an import failure and `/fundamental` never calls it - a fundamentals provider answers with one snapshot of ratios, and a quarter cannot come out of one.
- `financials/enrichment/stockanalysis_quarters.py` is the database side: which periods the table is missing, the currency and fiscal-calendar guards, the cooldown, and the write through the store the Yahoo enrichment uses (`financials/enrichment/statement_store.py`).

So `/fundamental/deep` answers with the longer series without a route of its own.

Five rules shape the backfill:

- **The scale is read from the page** ("Financials in millions EUR."). A page that does not state it is refused: a table in thousands read as millions is a thousand times too large, and a written period is never revisited.
- **A row that does not line up with its dates is refused** rather than matched by position, and a header row that names one period end twice is not read at all — the site sets the trailing-twelve-month column beside the quarter it closes with.
- **The page has to belong to the series.** The currency it names must be the currency the stored statements were reported in; a page without a currency, or with another one, is not written. The same holds for the spacing: six-month periods (LVMH, Nestlé, most UK, HK and AU issuers) are refused, because stored as quarters they make every trailing-twelve-month sum add up two years.
- **A period the database already holds is never replaced**, and a period within ten days of a stored one counts as the same quarter: Yahoo normalises a 52/53-week fiscal year to the month end while the site publishes the real week (Apple: 2025-09-30 against 2025-09-27). The write is an `ON CONFLICT DO NOTHING` insert on the statement key, so the database decides even when another enrichment stored the same quarter while the page was in flight.
- **Nothing is fetched without a reason.** The backfill is off by default (`STOCKANALYSIS_MIN_QUARTERS=0`: the site's terms forbid automated collection, so switching it on is an operator decision); an asset that holds no income statement at all — an ETF, a fund, an index — is never asked; and an attempt that added nothing keeps that asset quiet for `STOCKANALYSIS_COOLDOWN_SECONDS` (21600 by default, 0 switches it off).

The step runs after the statements of the Yahoo enrichment and outside its parallel gather: it counts what that step wrote. The database work runs through `concurrency.run_sync`, off the event loop.

The cooldown is a traffic guard, not stored state: it lives in the memory of the process that
made the attempt. It starts empty after a restart, every worker keeps its own, and an entry is
kept per asset and ticker for as long as the process runs - a few bytes each, never written
back. An operator running several workers therefore sees each of them pay one attempt of its
own before it stays quiet, and nothing is shared between them.

### Specialized Endpoints

- **`GET /insider-transactions/{ticker}`**: queries `SECEdgar` for insider transaction declarations (Form 4). Result cached for 12 hours. The filings are listed by `data.sec.gov/submissions/CIK….json`; each Form 4 is read from its XML data file, named by `primaryDocument` without its `xsl…/` folder (that folder holds the version rendered for reading).
- **`GET /etf/{isin}/details`**: queries `JustETF` for ETF metadata (fees, AUM, replication method, 1/3/5 year performance, top holdings). An ISIN known as something other than an ETF is refused. The answer is cached 24 hours in Redis; it is **not** written to the `etf_details` and `etf_holdings` tables, which no code fills today.
- **`GET /index/{index_name}/constituents`**: queries `IndexConstituents` for S&P500, CAC40, NASDAQ100, or DAX components. The result is cached 7 days in Redis.
- **`GET /quote/{ticker}`**: returns a `QuoteSnapshot` from the Redis cache (`quote:ticker`). If missing, returns the delayed Yahoo price of the ticker **as typed** (`source: yfinance`, `is_realtime: false`); this fallback does not go through the verified symbol of the listing. A `GET` changes nothing by default: the realtime subscription is started in the background only with `subscribe_if_missing=true` and a full-access key; a read-only key never starts it. `GET /openbb/quote/{ticker}` (the OpenBB quote widget) never starts it, whatever the key: its ticker is streamed once subscribed with `POST /realtime/subscribe`.
- **`GET /quotes`**: batch version of the above for a list of tickers separated by commas, cut to the first 20. It never starts a subscription.

## Fundamental Providers

Fundamental providers are declared in `main.py` in two tuples, imported when the module is loaded, and executed by `FinancialProviderRunner`: all the providers asked for a request run in parallel, each with a 12-second limit.

**Queried by `/fundamental`** (`PROVIDER_SPECS`): ZoneBourse, GoogleFinance, Boursorama, Barrons, wallStreetJournal, Marketwatch, MorningStar, Investing, Gurufocus, Fortuneo, BourseDirect, Msn, InvestirLesEchos, YahooFinance. The `provider` parameter restricts a request to some of them.

Investing reads the equity page of its search result (`/search/service/SearchInnerPage`, searching by ISIN first when given and taking among its listings the one of the place named by the ticker suffix, then by bare ticker matched against the symbol, country flag and exchange of the quote — a bare ticker prefers a United States listing and a symbol that is not found gives nothing —, with `api.investing.com/api/search/v2/search` and then `endpoints.investing.com/pd-instruments/v1/instruments/search` — the search box of the site, which resolves ISINs, shares only and never a CFD — as fallbacks; a `provider_url` skips the search, and only an equity page (`/equities/…`) of `www.investing.com` or `fr.investing.com` is ever read, whether it comes from a mapping or from a search answer; an ISIN shown by the page that differs from the one asked gives nothing, and `INVESTING_USER_AGENT` overrides the default `User-Agent` of the fixed session headers shared with `InvestingComNewsProvider`), in English (`www.investing.com`) or in French (`fr.investing.com`, the decimal comma decided by `<html lang>`): the name (without the symbol in parentheses), the last price, its change and its currency, the key figures written as `<dt>`/`<dd>` pairs (the `<dd>` being the next element, whatever text or comment separates them): ISIN, PE, EPS, dividend per share and yield, market capitalisation, shares outstanding, revenue, net income, EBITDA, EV/EBITDA, book value per share, P/B, ROA, ROE, gross margin, beta, previous close, volumes and the 52-week range, and the industry, sector and staff of the company profile. Its ROA, ROE, gross margin and dividend yield are displayed percentages.

MorningStar reads two JSON services of Morningstar, never the quote page of global.morningstar.com: that page is filled in the browser by JavaScript components and answers a script with an AWS WAF challenge (HTTP 202). The screener of `lt.morningstar.com` (50 rows a page: funds come first for a short ticker) turns an ISIN, or a ticker sent without its Yahoo suffix, into the Morningstar identifier of a listing (`0P0000OQN8`): only a share (`0P…`, never a fund) whose ISIN is the one asked is taken, or whose ticker is, on the place the suffix names (`AIR.PA` is Paris, never AAR Corp in New York; a ticker without suffix prefers a United States listing). An identifier, or a page URL holding one (a mapping), skips the search. `api-global.morningstar.com/sal-service` then gives the overview of the listing (`equityOverview`: name, last close and currency of the listing, market capitalisation, volumes, 52-week range, P/S, P/B, PE, trailing and forward dividend yields as ratios, price to fair value, star rating, style box) the profile of the company (`companyProfile`: sector, industry, staff, website, country) and the trading information of the listing (`tradingInformation`: beta, shares outstanding and float given in millions, shares shorted, short ratio and short percentage of the float, a percentage), the three read in parallel; a service that fails leaves its fields empty. The `ApiKey` and `X-API-REALTIME-E` headers are public constants of the components of the site, replaced by `MORNINGSTAR_SAL_API_KEY` and `MORNINGSTAR_SAL_REALTIME_TOKEN` when set. Figures reserved to paying users (`_PO_`) are left out. `provider_url` is the quote page of the listing.

Boursorama reads the quote page of a share (`/cours/<symbol>/`) or of a tracker (`/bourse/trackers/cours/<symbol>/`) found by `/recherche/ajax` (the ISIN first, taking among its listings the one of the place named by the ticker suffix — `MC.PA` Euronext Paris, `MOH.DE` XETRA — a bare ticker preferring a United States listing; then the ticker without its suffix, matched against the symbol and place of each result, `AIR` giving AAR Corp in New York, never `ALAIR`), or a Boursorama URL given as ticker or `provider_url`, read without a search. Only those pages of `boursorama.com` are read: derivatives, indices, funds and the news links of the search are never taken, and a suffix naming a place Boursorama is not mapped for gives nothing. It gives the ISIN, the eligibility (PEA, SRD…), the ESG data, the P/E, yield, EPS, revenue and net income of its key figures, and the risk level of a tracker.

ZoneBourse reads the quote page found by its search (`/async/search/quick`, searching by ISIN first when given — among the companies (`type=company`), then, for an ISIN they do not hold, among every instrument (`type=""`, where the ETFs are), taking there only a share or ETF page — otherwise by bare ticker matched against the symbol, the country flag and the currency of the row: a row whose cells cannot be read is never taken for a ticker, and a ticker without a known Yahoo suffix prefers the United States row; a `provider_url` skips the search, only for a quote page of `zonebourse.com`, read in HTTPS, a rule `ZoneBourseNewsProvider` shares; `ZONEBOURSE_USER_AGENT` overrides the default `User-Agent` of the fixed session headers shared with `ZoneBourseNewsProvider`, which send no `Referer`). The page found is the synthesis page of the main listing: when its currency is not one of the place the ticker suffix names (`AZN.ST` in SEK, a page in GBP), the price, the currency and the target price are left out, the figures of the company kept. It gives the name, the ISIN and the sector of the header (the ISIN goes to `isin`, the ticker asked is kept), the last price and its currency, the analysts' consensus (`consensus`, `analyst_count`, `target_price`), the staff (`employees`), the MSCI ESG rating, and from the valuation and financial tables, in the currency the page shows first, the market capitalisation, the enterprise value, EV/revenue, the float (`float_percent`, as displayed), the revenue, the net income and the net debt. The PER, the revenue, the net income, the net debt and EV/revenue are estimates of the current fiscal year. Its margins and dividend yield are displayed percentages, declared in `monitoring/units.py`.

Gurufocus reads one page per share, its summary (`/stock/TSLA/summary`, `/stock/XPAR:AIR/summary`), rendered on the server: each figure is taken from the table row whose label links to its term (`/term/fscore/…`), never from the first number of the page. It gives the GF Score (`/100`), the Piotroski F-Score (`/9`, anything else dropped), the Beneish M-Score, the Altman Z-Score, the ROIC, the PE ratio, the net and operating margins, the debt to equity, the EPS and the revenue (displayed in millions) of the last twelve months. The scores and the ROIC have ranges in `FIELD_RANGES`; ROIC and the net and operating margins are declared as percentages in `monitoring/units.py`. The net margin of the scraped providers (`profit_margin`) has the range of `net_margin`.

**Specialized providers** (`SPECIALIZED_PROVIDER_SPECS`), each behind its own route:
- `SECEdgar` – insider transactions (US only, Form 4)
- `JustETF` – ETF metadata (fees, AUM, replication, performance)
- `OpenFIGI` – identifier lookup (ISIN or ticker → FIGI, name, exchange code); it is loaded and no route calls it
- `IndexConstituents` – index constituents (S&P500, CAC40, NASDAQ100, DAX)
- `Treasury` – the daily par yield curves of the US Treasury, nominal since 1990 and real (TIPS) since 2003, one CSV file per year, read by `macro/treasury_curves.py` for the `/macro/treasury` routes
- `OECD` – the monthly 3-month interbank rate of every country the OECD publishes, in one request, read by `macro/short_rates.py` for the risk-free rates of `/risk`
- `BankOfEngland` – the monthly mean of SONIA, the overnight rate of the pound, from 1997, in one request to the Interactive Statistical Database of the Bank of England; read by `macro/short_rates.py` for the risk-free rate of the pound in `/risk`, since the OECD stopped its rate of the United Kingdom
- `CFTC` – the weekly Commitments of Traders reports of the CFTC, futures only: Legacy since 1986 (non-commercial, commercial and non-reportable positions of every market), Traders in Financial Futures and Disaggregated since June 2006 (types of traders of the financial and the commodity markets); one zip per report and year, the years up to 2016 in one zip per report. A file is read whole or not at all (layout, dates, lines given twice, positions adding up to the open interest); read by `macro/cot_reports.py` for the `/cot` routes
- `ESEF` – the annual reports of the companies listed in the European Union, in the European Single Electronic Format, from filings.xbrl.org (XBRL International, free, no key; the index is not complete: no German filing is found), and the LEI of an ISIN from GLEIF; the numbers of a filing are read from its xBRL-JSON (the totals, without breakdown; the end of a period is exclusive; the periods come from the facts, never from the index); a file is read whole or not at all, two values of one fact drop it

The providers of `/fundamental` return a `FinancialMetrics` Pydantic model. By default the answer of a provider keeps the fields declared by the model and drops the extra ones the provider added; the extra fields are kept for a provider named in the `provider` parameter, and always for YahooFinance, whose extra fields feed the rendered document. The names above are the ones accepted by the `provider` parameter (in any case) and the keys of the answer.

Sites protected by an anti-bot service increasingly refuse a direct request from a personal connection (typically with a `403`); a provider then reports an error and the others answer. The outbound proxy setting of the HTTP layer (`FONREX_PROXY_URL`, see [News Providers](#news-providers)) is the place where such a relay plugs in.

`financials/service.py` provides a separate, older aggregator for `/stocks/{ticker}/financials`:

1. Providers by ticker, currently `YFinanceProvider`.
2. Eventual ISIN extraction.
3. Providers by ISIN, currently `BourseDirectProvider`.
4. Merging of the first non-null values into a `StandardFinancials` model.

This route asks Yahoo for the ticker as typed and uses neither the catalogue, the verified symbols nor the `ValidationLayer`; `/fundamental` is the maintained path.

## Financial News Service

The `NewsService` (`news/news_service.py`) is the central news aggregation component. It orchestrates the news providers listed below, deduplicates articles, persists them in the database, and exposes them via Redis.

### Pipeline Architecture

```mermaid
flowchart TD
    Client -->|GET /news/ticker| API[routers/news.py]
    API --> NS[NewsService.get_news]
    NS --> Cache{Redis Cache\nhit?}
    Cache -->|Yes| Response[NewsResponse cached=True]
    Cache -->|No| Resolve[Asset + Mappings Resolution]
    Resolve --> Gather[asyncio.gather — all providers]
    Gather --> P1[YFinance]
    Gather --> P2[Google Finance]
    Gather --> P3[ZoneBourse]
    Gather --> P4[Boursorama]
    Gather --> P5[Investing.com]
    Gather --> P6[MarketWatch]
    Gather --> P7[MSN Finance]
    P1 & P2 & P3 & P4 & P5 & P6 & P7 --> LangFilter[Language filter]
    LangFilter --> Dedup[Deduplication\nURL + Title similarity]
    Dedup --> Cut[Cut to limit]
    Cut --> Upsert[Upsert news_articles\nON CONFLICT url\nif the instrument is known]
    Upsert --> SetCache[SET Redis TTL 1800s]
    SetCache --> Response2[NewsResponse cached=False]
```

### Deduplication

Deduplication occurs in two passes:

1. **URL Normalization**: lowercase, UTM parameter removal (`utm_source`, `utm_medium`, etc.), `#` fragment removal, trailing slash removal. Of two articles pointing to the same normalized URL, the first one received is kept.
2. **Title Similarity**: `difflib.SequenceMatcher` compares normalized titles (lowercase, punctuation removed). If the ratio reaches the `NEWS_DEDUP_SIMILARITY` threshold (default `0.85`), the most recent article is kept. This method is external dependency-free.

Articles are sorted by `published_at DESC` after deduplication, then cut to the requested `limit`. Each provider is asked for twice that number. With `language`, an article whose language is known and different is removed before deduplication.

The articles are written to `news_articles` only when the ticker is known to the catalogue. The cache key is `news:{ticker}:{limit}:{language}` (`all` without a language filter): each language has its own entry, since the filter is applied before the articles are kept.

### Provider Mappings

The `NewsService` loads the active mappings of the instrument and hands each provider the one whose `provider_name`, in lower case, equals the `mapping_key` of the news provider, else its name. A mapping belongs to a listing (`asset_listing_id`) or to the whole instrument (NULL); the import binds every mapping it writes to a listing. For each provider, the mapping of the listing the ticker names wins, then the one of the instrument, then the one of another listing (the primary listing first, then the oldest mapping): the news of `AIR.PA` read the Google Finance page of Paris, and those of `AIR.DE` still read the ZoneBourse page the import attached to the Paris listing, since a company has the same news on every place. Boursorama is the exception (`mapping_scope = "listing"`): its page belongs to one place (`1rPAIR` in Paris, `1zAIR` on XETRA), so it never reads the mapping of another listing and searches the page of the listing asked instead. When several listings share the ticker, the primary listing wins, then the oldest one. Four providers read it, each sharing the mapping of the fundamental provider of the same site: ZoneBourse (`ZoneBourse`), Boursorama (`Boursorama`), Google Finance (`mapping_key = "googlefinance"`, the `GoogleFinance` mapping created by the CSV import) and Investing.com (`mapping_key = "investing"`, the `Investing` mapping; a mapping named `investing_com` is still read). Every provider also receives the ISIN of the instrument and the exchange of the listing the ticker names (`AssetListing.exchange`, else `Asset.exchange`); the three other providers build their request from the ticker alone (exchange suffix, etc.).

Without a mapping, ZoneBourse, Boursorama and Investing.com find the quote page with the search of their fundamental provider (`resolve_page_url`: the ISIN first, the listing of the place the ticker names; then the ticker without its suffix, matched on its symbol and place), in the same HTTP session as the news request. For an instrument of the catalogue, the page found is stored in `asset_mappings` for the listing (`provider_name` as in `PROVIDER_SPECS`, `source` `isin_search` or `ticker_search`, `confidence_score` 1.0): one row per listing and provider (`uq_asset_listing_provider`), updated when found again, never over a mapping whose `source` is `manual`. The next request reads it without searching, and `/fundamental` reads the same row. The stored URL is the quote page of the instrument (`https://www.zonebourse.com/cours/action/LVMH-4669/`, `https://www.boursorama.com/cours/1rPMC/`, `https://www.investing.com/equities/l.v.m.h.`), never its news tab, which each provider derives from it. The page is stored only once its news page answered: a search that finds nothing, a news page refused, missing or unreachable (HTTP 403, 404, 500, a Cloudflare challenge) or a page of another site writes nothing, and the next request searches again. A database error while storing is logged: the news are answered all the same.

`GoogleFinanceNewsProvider` resolves the `SYMBOL:EXCHANGE` of the quote page in this order: the mapping URL (only `http(s)://(www.)google.com/finance/quote/SYMBOL:EXCHANGE`, any other URL is ignored without a request), a mapping ticker written `SYMBOL:EXCHANGE` or `EXCHANGE:SYMBOL` (`NYSE:BRK.B` included), the Yahoo suffix of the ticker (`.PA` → `EPA`, `.TO` → `TSE`, `.HK` → `HKG`; `BRK.B` is a share class), the exchange of the listing (MIC, Yahoo or Google code: `NYQ` → `NYSE`, `NMS` → `NASDAQ`, `PCX` → `NYSEARCA`, `XPAR` → `EPA`…), then the ISIN through the search service of the site (RPC `XB3kn`). When Google answers the page of the mapping with its "no such quote" page (a wrong or stale mapping, such as `BRK:NYSE` for `BRK.B`), the resolution goes on from the ticker without asking that page again; a refused page or a network failure stops there. A bare ticker left unresolved is tried on NASDAQ, unless the listing has an exchange this table does not know (Dublin, Warsaw…) and the ISIN is not a US one: such a ticker may name another company in New York, so no page is requested; only Google's "no such quote" page (HTTP 200, title `Google Finance`) leads to the search, which names its US exchange (NYSE, NYSEARCA, NYSEAMERICAN, BATS, OTCMKTS), or to NYSE when the search does not answer. A real quote page without news gives no article and no other request. The suffix comes before the exchange because the exchange may be the one of the instrument rather than of the listing: `SAP.DE` stays in Frankfurt. A ticker holding anything but letters, digits and `.-_^` is never put in a URL, and a network failure after the retries gives no article, as for the other providers.

### News Providers

| Provider | Source | Method | Language |
| --- | --- | --- | --- |
| `YFinanceNewsProvider` | Yahoo Finance | Native JSON `Ticker.get_news(count=limit)` via `run_sync()` (`content` shape of yfinance 1.8, old flat shape as fallback; articles without a URL are skipped); asked with the ticker as typed | `en` |
| `GoogleFinanceNewsProvider` | Google Finance | Server-rendered news cards of the quote page (`?hl=en`), found by structure (external link next to a publisher and date header), English relative dates | `en` |
| `ZoneBourseNewsProvider` | ZoneBourse | Server-rendered `table#newsScreener` of `/cours/action/<slug>/actualite/` (singular: the plural redirects to the synthesis page); date from `data-utc-date` (UTC), publisher from the badge of the row. Shares only: an ETF has no news tab | `fr` |
| `BoursoramaNewsProvider` | Boursorama | Server-rendered `div.c-list-details-news` of `/cours/actualites/<symbol>/` (`1rPMC`, `AAPL`); no `<time>` tag: `DD.MM.YYYY` and `HH:MM` in two `span.c-source__time`, time of Paris converted to UTC; summary without "Lire la suite". Shares only: trackers have no news tab | `fr` |
| `InvestingComNewsProvider` | Investing.com | `/equities/<slug>-news` of the edition of the equity page, the session headers of `InvestingProvider`, Cloudflare challenge detection; behind a proxy only (see below); dates in UTC; publisher from `news-provider-name` or `article-provider-link` | `en`, `fr` on `fr.investing.com` |
| `MarketWatchNewsProvider` | MarketWatch | page `/investing/stock/{ticker}` (`countrycode` EU, no `/news`), time in milliseconds UTC of `div.element--article[data-timestamp]` (`data-est` is US Eastern time), `article__provider` and `article__author`; behind a proxy only (see below) | `en` |
| `MSNFinanceNewsProvider` | MSN Finance | `csautosuggest` (bare symbol, listing checked by symbol and country) then the JSON feed `MSN/Feed/me`, kept only for the cards tagged with the `SecId` (`financeMetadata.stocks`); no HTML fallback; key `MSN_FINANCE_API_KEY` shared with `Msn` | `en` |

All providers — news, fundamentals scrapers and specialised providers — inherit from `BaseFinancialProvider` (`financials/providers/base.py`), the single place where an HTTP client is created: `_session()` (several requests sharing cookies, used by the scrapers for "search then page"), `_get()`, `_get_json()`, `_post_json()` and `new_sync_client()` (legacy synchronous justETF scraper). The module applies one policy to all of them: three attempts by default, with an exponential pause (1 s, then 2 s) on network errors and on the statuses 429, 500, 502, 503 and 504 (the other statuses, 401/403/404 among them, are final), a limit of simultaneous requests per provider (`FONREX_PROVIDER_MAX_CONCURRENCY`, 4 by default, or a class-level `_semaphore`), and an optional outbound proxy (`FONREX_PROXY_URL`, restricted to some providers with `FONREX_PROXY_PROVIDERS`; the name of a site selects both its fundamentals and its news provider: `Investing` and `investing_com`, `Msn` and `msn_finance`, `GoogleFinance` and `google_finance`). `tests/test_provider_http_policy.py` fails if a provider creates its own client. No pause follows the last attempt, and a `Retry-After` longer than 10 seconds is capped. Helpers: User-Agent rotation, `_safe_float()` (the common number reader, `financials/numbers.py`). An exception in a news provider is caught by `_safe_fetch` and returns `[]` without blocking the others. The providers that read Yahoo through the `yfinance` library (fundamentals, news) do not go through this HTTP client: the policy above does not apply to them.

MarketWatch (DataDome answers HTTP 401) and Investing.com (Cloudflare answers HTTP 403) refuse almost every direct connection. They are `requires_proxy_by_default` providers: without a proxy that covers them (`FONREX_PROXY_URL`, restricted or not by `FONREX_PROXY_PROVIDERS`), the `NewsService` does not call them and logs one `INFO` line. Naming them in `NEWS_PROVIDERS` calls them anyway, for an instance whose address is not blocked.

A provider refused (HTTP 401 or 403) on three requests in a row, with no article, is paused for 30 minutes after one `WARNING` that names the provider and the status; nothing more is logged and nothing is sent until the pause ends, then one request tries again. A request that answers, even with no article, ends the series; a crash or a status other than 401/403 is not a refusal. The pause is kept for the whole process.

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `NEWS_PROVIDERS` | empty | Comma-separated news providers to call (`yfinance`, `google_finance`, `zonebourse`, `boursorama`, `investing_com`, `marketwatch`, `msn_finance`; `yahoo`, `googlefinance`, `investing` and `msn` are accepted). Empty: all of them, except the proxy-only ones without proxy. An unknown name is logged and ignored |
| `NEWS_CACHE_TTL` | `1800` | Redis TTL in seconds |
| `NEWS_DEFAULT_LIMIT` | `20` | Default number of articles |
| `NEWS_MAX_LIMIT` | `100` | Maximum accepted limit |
| `NEWS_DEDUP_SIMILARITY` | `0.85` | Title similarity threshold for deduplication |
