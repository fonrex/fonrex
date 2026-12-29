# Data Model and Identity Resolution

This document details the relational and TimescaleDB schema (`models.py`) and the rules that resolve a ticker or an ISIN to an instrument and listing. For the high-level system map, routes and migrations, see [ARCHITECTURE.md](../ARCHITECTURE.md).

## Data Model

The identity of an instrument is separated into three levels:

- `assets` represents the canonical financial instrument. An ISIN should ideally identify a single instrument.
- `asset_listings` represents a listing of an instrument: ticker, exchange, currency, source, primary/active status, and the day it started on that exchange (`listed_since`, `NULL` when unknown).
- `asset_mappings` represents the provider-specific identifiers for an instrument or a listing.

This separation is necessary because:

- The same ISIN can be listed under multiple tickers, exchanges, or currencies.
- The same ticker can designate different instruments depending on the market, for example a stock and an ETF.
- Not all providers accept the same identifier: some want a Yahoo ticker, others an ISIN, others a URL or an internal code.

```mermaid
erDiagram
    ASSETS ||--o{ ASSET_LISTINGS : "has listings"
    ASSETS ||--o{ ASSET_MAPPINGS : "has global mappings"
    ASSET_LISTINGS |o--o{ ASSET_MAPPINGS : "has provider mappings"
    ASSET_LISTINGS ||--o{ PRICES_EOD : "has a price series"
    ASSETS ||--o{ PRICES_EOD : "instrument of the series"
    ASSETS ||--o{ FUNDAMENTALS : "has fundamentals (legacy)"
    ASSETS ||--o| FUNDAMENTALS_HIGHLIGHTS : "has highlights"
    ASSETS ||--o{ FINANCIAL_STATEMENTS : "has financial statements"
    ASSETS ||--o{ EARNINGS_HISTORY : "has EPS history"
    ASSETS ||--o| ANALYST_RATINGS : "has ratings"
    ASSETS ||--o| ETF_DETAILS : "has ETF details"
    ASSETS ||--o{ ETF_HOLDINGS : "has ETF holdings"
    ASSETS ||--o| ESG_SCORES : "has ESG scores"
    ASSETS ||--o{ EARNINGS_TREND : "has estimates"
    ASSETS ||--o{ OUTSTANDING_SHARES_HISTORY : "has capital history"
    ASSETS ||--o{ INGEST_LOG : "has ingestion logs"
    ASSETS ||--o{ PRICES_INTRADAY : "has intraday prices"
    ASSETS ||--o| REALTIME_SUBSCRIPTIONS : "has a realtime subscription"
    ASSETS |o--o{ NEWS_ARTICLES : "has news"

    MACRO_RATES_CACHE {
        int id PK
        string series_id
        string label
        numeric value
        string unit
        date observation_date
        timestamp fetched_at
    }

    USAGE_LOGS {
        int id PK
        string api_key_id "fingerprint of the key, never the key"
        string endpoint
        string method
        int status_code
        int latency_ms
        string provider_used
        bool cache_hit
        string cost_bucket
        string ip_address
        text user_agent
        timestamp created_at
    }

    PROVIDER_HEALTH_LOG {
        int id PK
        timestamp checked_at PK
        string provider_name
        string ticker
        string field
        numeric value_received
        numeric value_expected_min
        numeric value_expected_max
        numeric consensus_value
        numeric deviation_pct
        string status
        string check_type
    }

    PROVIDER_HEALTH_DAILY {
        int id PK
        string provider_name
        date date
        int checks_total
        int checks_ok
        int checks_outlier
        int checks_null
        int checks_timeout
        numeric success_rate
        int avg_latency_ms
        bool canary_passed
        bool is_healthy
    }

    PROVIDER_ALERTS {
        int id PK
        string provider_name
        string alert_type
        string severity
        text description
        string ticker
        string field
        numeric value_received
        string value_expected
        timestamp created_at
        timestamp resolved_at
        bool is_resolved
        text resolution_note
    }

    ASSETS {
        int id PK
        string ticker
        string isin
        string name
        string display_name
        string official_symbol
        string exchange
        string currency
        string quote_type
        string sector
        string industry
        string logo_path
    }

    ASSET_LISTINGS {
        int id PK
        int asset_id FK
        string ticker
        string exchange
        string currency
        string source
        bool is_primary
        bool is_active
        date listed_since
        string listed_since_source
    }

    ASSET_MAPPINGS {
        int id PK
        int asset_id FK
        int asset_listing_id FK
        string provider_name
        string provider_ticker
        string provider_url
        string source
        float confidence_score
        bool is_active
        int failure_count
        timestamp last_verified_at
    }

    PRICES_EOD {
        int asset_listing_id PK, FK
        string resolution PK
        timestamp time PK
        int asset_id FK
        float open
        float high
        float low
        float close
        float adj_close
        bigint volume
        bool adjusted
        string source
        float dividend
        float split_ratio
    }

    PRICES_INTRADAY {
        timestamp timestamp PK
        int asset_id PK, FK
        float open
        float high
        float low
        float close
        bigint volume
        string resolution
        string source
    }

    REALTIME_SUBSCRIPTIONS {
        int id PK
        int asset_id FK "unique"
        string ticker
        string tv_exchange
        string tv_symbol
        bool is_active
        timestamp subscribed_at
        timestamp last_tick_at
        bigint tick_count
    }

    FUNDAMENTALS {
        timestamp timestamp PK
        int asset_id FK
        numeric market_cap
        numeric pe_ratio
        numeric dividend_yield
        json extra_metrics
    }

    FUNDAMENTALS_HIGHLIGHTS {
        int id PK
        int asset_id FK
        timestamp fetched_at
        string source
        numeric market_cap
        numeric enterprise_value
        numeric pe_ratio
        numeric roe
        numeric roa
        numeric dividend_yield
        numeric beta
        bigint shares_outstanding
        numeric debt_to_equity_ratio
        numeric debt_to_assets_ratio
        numeric net_debt_to_ebitda
        numeric interest_coverage_ratio
        numeric actual_cost_of_debt
        string cost_of_debt_source
    }

    FINANCIAL_STATEMENTS {
        int id PK
        int asset_id FK
        string statement_type
        string period_type
        date period_end
        numeric revenue
        numeric ebitda
        numeric net_income
        numeric total_assets
        numeric total_equity
        numeric total_debt
        numeric operating_cashflow
        numeric free_cashflow
    }

    EARNINGS_HISTORY {
        int id PK
        int asset_id FK
        string period
        date period_end
        numeric eps_actual
        numeric eps_estimate
        numeric surprise_pct
    }

    ANALYST_RATINGS {
        int id PK
        int asset_id FK
        string consensus
        numeric target_mean
        numeric target_low
        numeric target_high
        int nb_analysts
        int strong_buy
        int buy
        int hold
        int sell
        int strong_sell
    }

    ETF_DETAILS {
        int id PK
        int asset_id FK
        date inception_date
        numeric net_expense_ratio
        numeric total_net_assets
        string replication_method
        numeric return_1y
        numeric return_3y
        numeric return_5y
    }

    ETF_HOLDINGS {
        int id PK
        int etf_asset_id FK
        string holding_ticker
        string holding_name
        numeric weight
        string sector
        string country
    }

    ESG_SCORES {
        int id PK
        int asset_id FK
        numeric total_esg
        numeric environment_score
        numeric social_score
        numeric governance_score
        int controversy_level
    }

    EARNINGS_TREND {
        int id PK
        int asset_id FK
        string period
        numeric revenue_avg
        numeric revenue_growth
        string revenue_currency
        numeric eps_avg
        numeric eps_growth
        string eps_currency
    }

    OUTSTANDING_SHARES_HISTORY {
        int id PK
        int asset_id FK
        date date
        bigint shares
        string period_type
    }

    INGEST_LOG {
        int id PK
        int asset_id FK
        string ticker
        string resolution
        string source
        string status
        int records_added
        date from_date
        date to_date
        string error_msg
        int duration_ms
        timestamp created_at
    }

    NEWS_ARTICLES {
        int id PK
        int asset_id FK
        string title
        text summary
        string url UK
        string image_url
        string source
        string provider
        string author
        timestamp published_at
        timestamp fetched_at
        string sentiment
        numeric sentiment_score
        array related_tickers
        array related_isin
        string language
    }
```

Constraints, indexes, and compatibility:

- The diagram shows the columns that matter to understand the model, not every column: `models.py` is the reference.
- `AssetListing` is unique by `(asset_id, ticker, exchange, currency)` — constraint `uq_asset_listing_identity`, created with the table and re-asserted by migration 009.
- An instrument has at most one primary listing: the partial unique index `uq_asset_listings_one_primary` on `asset_listings (asset_id) WHERE is_primary` (migration 029, which first kept the oldest of the primary listings that older imports had left).
- `AssetMapping` is unique by `(asset_listing_id, provider_name)` (constraint `uq_asset_listing_provider`). `asset_listing_id` may be empty: the mapping then applies to every listing of the instrument. PostgreSQL does not treat two such rows as duplicates under that constraint, so the partial unique index `uq_asset_mappings_asset_provider` on `(asset_id, provider_name) WHERE asset_listing_id IS NULL` keeps one per provider (migration 031). `source` says where the identifier comes from (`csv_import`, `manual`, `isin_search`, `ticker_check`, `symbol_not_found`) and `last_verified_at` when it was last confirmed: see [Source Symbol](historical-and-import.md#3-source-symbol-historicalyahoo_symbolspy).
- `RealtimeSubscription` has a unique constraint `uq_realtime_sub_asset` on `asset_id`.
- `assets.isin` is protected by the unique partial index `uq_assets_isin_not_null` (`WHERE isin IS NOT NULL`), created by migrations 001 and 004. Migration 009 merges the duplicates left in older databases and creates the index where it was still missing. A single `Asset` per ISIN is guaranteed at the database level.
- The old columns `assets.ticker`, `assets.exchange`, and `assets.currency` remain for legacy compatibility, but reliable identity goes through `asset_listings`.
- `assets.gic_sector`, `gic_group`, `gic_industry` and `gic_sub_industry` (migration 005) stay empty until a real GICS source exists: nothing writes them. The `GicSector`, `GicGroup`, `GicIndustry` and `GicSubIndustry` fields of the `General` section of `/fundamental` are always null: the asset profile it reads (`AssetRepository._asset_to_dict`) does not carry these columns. Yahoo publishes no GICS; its sector and industry are stored in `assets.sector` and `assets.industry` by the profile step of the enrichment. Earlier versions copied Yahoo's sector and industry into `gic_sector` and `gic_industry`; those values are not cleared.
- `prices_eod` holds one row per **listing, resolution and trading session**: its primary key is `(asset_listing_id, resolution, time)`. Prices belong to a listing (a ticker on an exchange, in a currency), not to the instrument: the EUR and USD listings of one ETF are two series, and a weekly bar never replaces a daily one. `time` is the date of the session on its exchange, stored as midnight UTC of that date (8 January in Paris and in New York are both `2024-01-08 00:00+00`). `asset_id` is kept on the row for instrument-wide statistics, with the index `ix_prices_eod_asset_resolution_time` on `(asset_id, resolution, time)`.
- `prices_eod` is a **TimescaleDB hypertable** on `time`, compressed by `(asset_listing_id, resolution)` with a policy that compresses the chunks older than 14 days (migration 014).
- `prices_eod.dividend` and `prices_eod.split_ratio` (migration 032) hold the corporate actions of a session, on its ex-date, as Yahoo gives them with the prices. A bar stored before the migration gets them when its series is next ingested (fetched again in full, `historical/adjustment.py`).
  - `dividend` is the cash dividend per share, `split_ratio` the new shares for one old (`4.0` for a four-for-one split). For both, `0` means that the source says there was none, and `NULL` that it says nothing: a TradingView bar, a bar stored before the migration, a resolution other than `1D`. **An unknown dividend is never written as `0`.**
  - The dividend is in the currency and unit of `close` (pence for a listing quoted in pence) and adjusted for splits like it. It is the gross amount, before withholding tax.
  - Known limits: ordinary and special dividends of one session are one sum; returns of capital and spin-offs are not told apart; the payment, record and declaration dates are not stored. `prices_weekly` and `prices_monthly` carry neither column.
- `prices_weekly` and `prices_monthly` are TimescaleDB continuous aggregates of the daily bars, per listing, refreshed once a day. `QueryService.get_history()` reads them only when no `1W` or `1M` row is stored for the listing.
- `prices_intraday` is a **TimescaleDB hypertable** partitioned daily (`chunk_time_interval => INTERVAL '1 day'`) and has a composite index `ix_prices_intraday_asset_ts` on `(asset_id, timestamp)`. An automatic retention policy purges candles older than 30 days.
- `ingest_log` has indexes on `asset_id` and `created_at` to efficiently track ingestion activity.
- `fundamentals_highlights` holds the last snapshot of an instrument (valuation, profitability, dividend, short interest, solvency), written by `YFinanceEnricher` (`financials/enrichment/yfinance_enricher.py`) and read by `DatabaseService.get_deep_fundamentals()`; `fetched_at` dates it. The enricher updates the row of the instrument or creates it: there is one row per instrument by convention, no constraint enforces it. `dividend_yield` is a ratio (`0.0032` for 0.32 %); migration 015 converted the percentages stored before. `roic` is not filled because Yahoo publishes no ROIC. The ROIC of each fiscal year is the one of `GET /ratios/{ticker}`.
  - The event dates (`dividend_ex_date`, `dividend_pay_date`, `next_earnings_start`, `next_earnings_end`, `next_earnings_estimated`; migration 035 for the earnings) are the last ones Yahoo gave, read by `GET /calendar`. `event_dates_read_at` dates their reading: `fetched_at` moves with any update of the row, the solvency ratios included. `NULL` means unknown, and no date is guessed from the past quarters.
- `fundamentals` is the legacy table of the first schema: nothing writes it any more, and its only reader (`DatabaseService.get_fundamental_data()`, as a fallback for an instrument without highlights) is not called by any route.
- `financial_statements` holds **one row per statement type**, fiscal period and frequency: the income statement, the balance sheet and the cash-flow statement of a fiscal year are three rows, each filling only its own columns. A calculation never reads "the latest row": it goes through `financials/fiscal_years.py`, which puts the rows of a year together (the debt of the balance sheet next to the interest of the income statement). The lines the ratios and scores need were added by migration 030: `total_current_assets`, `total_current_liabilities`, `ppe_net` and `accounts_payable` on the balance sheet, `income_before_tax` on the income statement. A bank or an insurer publishes an unclassified balance sheet: its current assets and liabilities stay `NULL`, never zero, and a ratio that needs them has no value. `FiscalYear.classified_balance_sheet` tells such a balance sheet from a line missing in the data: read from the facts of a filing for the SEC and the ESEF (`financials/xbrl_mapping.py`); for Yahoo, guessed in `financials/fiscal_years.py` from the current totals (one of them: `true`; total assets without them: `false`; no balance sheet: `null`), since Yahoo gives no other sign of the presentation.
  A refresh never turns a stored figure into `NULL`: when Yahoo no longer gives a line of a period (its oldest quarter is often an almost empty column), the figure stored by an earlier enrichment stays, and only the lines that have a value, a real `0` included, are written. The one deliberate clearing is `short_term_investments`, set to `NULL` when the cash comes from the line that already holds the investments (`Cash Cash Equivalents And Short Term Investments`), so that no ratio counts them twice. Whether a stored cash holds the investments depends on the line it came from, so a refresh of a stored balance sheet writes `short_term_investments` only when the same fetch also gives a cash line (either of the two), or when no cash is stored yet: investments fetched without a cash line are never added to a stored cash that may already hold them. A cash alone is still written next to stored investments: the narrow line (`Cash And Cash Equivalents`) leaves them out, and the combined one clears them. A fetch whose info has no `financialCurrency` keeps the stored `currency`. A period with no value for any line of its statement creates no row and leaves a stored row untouched (as does a refresh whose only value is investments it does not write), so `fetched_at` is the date of the last update of the row, not of the last enrichment. Earlier versions wrote every line on each refresh, `NULL` included, and an empty period created a row with no figure.
- Three columns of `financial_statements` are read from the Yahoo line defined like the SEC and ESEF figure (issue #80), published figures only, with no fallback to another line, so that every year holds the same definition:
  - `operating_income` is Yahoo's `Total Operating Income As Reported`. Yahoo's `Operating Income` is adjusted (unusual items left out) and is never read: a year without the as-reported line keeps `operating_income` `NULL`. The interest coverage of `fundamentals_highlights` (`interest_coverage_ratio`, the operating income over the interest expense) changes with it at the next enrichment: an operating loss shown as a profit by the adjusted line now gives a negative coverage.
  - `capex` is Yahoo's `Purchase Of PPE`, with Yahoo's sign (a negative cash flow). Yahoo's `Capital Expenditure` also counts the purchases of intangible assets and capitalised software and is never read, not even when `Purchase Of PPE` is missing (Iron Mountain publishes none): `capex` then stays `NULL`. `free_cashflow` stays Yahoo's own `Free Cash Flow` line, computed with that wider capex: `operating_cashflow - |capex|` (the fallback of the DCF when no free cash flow is stored) is therefore higher than Yahoo's free cash flow, by the purchases of intangible assets and capitalised software. The DCF leaves a year with an `operating_cashflow` but no `capex` out of that fallback, rather than counting it as no capex, which would take the whole operating cash flow as free cash flow; a published `0` is a figure.
  - `ppe_net` is Yahoo's `Net PPE`. Yahoo may include the operating-lease right-of-use assets in it (it publishes no narrower line), where a filing's `PropertyPlantAndEquipmentNet` leaves them out; `Gross PPE` is never read in its place.

  Earlier versions stored Yahoo's adjusted `Operating Income` and its `Capital Expenditure`. A re-enrichment writes the new lines, but a refresh keeps a stored figure when Yahoo gives no value for its column (issue #79, above), so a year without the new line would keep the value of the old definition. Before re-enriching after the upgrade, clear the two columns once, in one transaction (every row of `financial_statements` comes from Yahoo, the deep enrichment being its only writer; the SEC figures live in `xbrl_facts`, the ESEF ones in `esef_facts`):

  ```sql
  UPDATE financial_statements
     SET operating_income = NULL, capex = NULL
   WHERE operating_income IS NOT NULL OR capex IS NOT NULL;
  ```

  Until an instrument is enriched again, the DCF reads no operating income (its tax rate uses Yahoo's EBIT, as before) and no capex for it, and its stored `interest_coverage_ratio` keeps the value computed from the adjusted line. After the enrichment, a year whose interest expense is known but whose as-reported operating income is not gets a coverage of 0, as any year without an operating income already did.

  Run the steps in this order: first this `UPDATE`; then the count and deletion of the rows left with no figure, right below, so that it also deletes the rows this `UPDATE` leaves with no figure; then the re-enrichment.

  *Maintenance after the upgrade (once, by hand; no migration does it).* The rows left with no figure at all can be deleted: no reader gets anything from them, and the next enrichment creates the row again if Yahoo fills the period. The query reads every column of the row except the ones that name it (`id`, `asset_id`, `statement_type`, `period_type`, `period_end`) and `fetched_at` and `currency`, so it only matches rows where every figure column is `NULL`. If the clearing of the old `operating_income` and `capex` definitions (issue #80) also applies to the upgrade, run it first, then this count and deletion, so that the rows it leaves with no figure are deleted too. Count them first, then delete in a transaction and check that the count deleted is the one counted:

  ```sql
  -- Rows of financial_statements whose every figure column is NULL.
  SELECT count(*)
  FROM financial_statements AS fs
  WHERE NOT EXISTS (
      SELECT 1
      FROM jsonb_each(
          to_jsonb(fs) - ARRAY['id', 'asset_id', 'statement_type', 'period_type',
                               'period_end', 'fetched_at', 'currency']
      ) AS figure(name, value)
      WHERE figure.value <> 'null'::jsonb
  );

  BEGIN;
  DELETE FROM financial_statements AS fs
  WHERE NOT EXISTS (
      SELECT 1
      FROM jsonb_each(
          to_jsonb(fs) - ARRAY['id', 'asset_id', 'statement_type', 'period_type',
                               'period_end', 'fetched_at', 'currency']
      ) AS figure(name, value)
      WHERE figure.value <> 'null'::jsonb
  );
  COMMIT;  -- or ROLLBACK if the count differs
  ```

  Figures that an earlier refresh already replaced by `NULL` cannot be rebuilt from Yahoo, which no longer gives them: they can only come back from another source (a backup of the database, or the SEC and ESEF filings, which are kept apart in `xbrl_facts` and `esef_facts`).
- `esg_scores` additionally contains 15 boolean columns naming the controversial activities of the company (tobacco, coal, gambling, etc.). Its rows came from Yahoo Finance, which no longer publishes ESG data: nothing writes this table any more, the rows already stored are kept and still served.
- `etf_details` and `etf_holdings` are read by `get_deep_fundamentals()` for an ETF, but nothing in the application writes them: they stay empty unless they are filled by hand. `/etf/{isin}/details` answers from JustETF and Redis, without these tables.
- `earnings_history` holds one row per quarter of an instrument (`period`, the calendar quarter of `period_end`: `2025Q3` for 2025-09-30), with the reported and estimated EPS, their difference (`surprise`) and the surprise as a ratio (`surprise_pct`: `0.1273` for 12.73 %, as Yahoo gives it). yfinance gives the quarter end dates as the index of its table; rows without a date are not stored, and the enricher logs a warning when none could be.
- `analyst_ratings` holds one row per instrument, rewritten by each enrichment: the `mean`, `median`, `low` and `high` price targets of yfinance's `analyst_price_targets` (its `current` is the share price, not a target), the count of analysts from Yahoo's info (`numberOfAnalystOpinions`; empty when info is), and the votes of the current month: the `0m` row of `recommendations` (the first row without a `period` column), from which `consensus` is the majority vote. A column the current fetch has no value for is NULL, whether the row is new or refreshed: no current month leaves the five vote columns and `consensus` NULL (unknown, not "0 votes"), no price targets leaves the four targets NULL, and nothing from an earlier fetch is kept. A fetch with no targets, no votes and no count writes nothing: the stored row stays as it was, dated by its `fetched_at`. Earlier versions stored the share price as `target_mean`, the mean as `target_median`, no count and the votes of three months earlier; the next enrichment rewrites them.
- `earnings_trend` stores consensus estimates over four time horizons: `0q`, `+1q`, `0y`, `+1y`. These labels are relative to the day of the fetch. A row is unique on `(asset_id, period)`, and each enrichment rewrites it. `eps_currency` and `revenue_currency` (migration 033) are Yahoo's own for each estimate and may differ from each other and from the prices; `NULL` means unknown (a row stored before the migration), never the currency of the listing. `period_end` is the last day of the quarter or fiscal year of the row. The enricher reads it from the `endDate` of the items of Yahoo's `earningsTrend` module. yfinance drops this field from `earnings_estimate`, so the enricher reads the raw module that yfinance keeps on the ticker. The figures and the dates come from the same module, with Yahoo's default EPS methodology. When Yahoo gives no `endDate`, the enricher computes the date from `info`:
  - `0q` is `mostRecentQuarter` plus 3 calendar months, and `+1q` is 3 months later.
  - `0y` is `lastFiscalYearEnd` plus 12 months. `+1y` is 12 months after `0y`, the one from Yahoo or the computed one.
  - A month end stays a month end: 2026-09-30 gives 2026-12-31, then 2027-03-31.
  - When the computed `0y` ends more than 45 days before `0q`, `0y` and `+1y` move one year on. This occurs after a Q4 report, before Yahoo gives the new `lastFiscalYearEnd`. Then `0q` ends about 3 months after `0y`. A smaller gap does not move the year: Yahoo's `endDate` is a month end while `info` keeps the day of a 52/53-week year, and a 53-week year ends a week after `lastFiscalYearEnd` plus 12 months.
  - The computed dates are approximate for 52/53-week fiscal years. `endDate` is Yahoo's own label for the period, and Yahoo can move it to the month end.

  When Yahoo gives no EPS or no revenue estimate table, or a table without estimate columns, the enrichment changes no row and reports the step as skipped. When neither source gives a date, `period_end` is NULL and the row is still stored. When `numberOfAnalysts` is 0 for the EPS or for the revenue, its `avg`, `low`, `high` and `growth` are NULL, and its count of analysts stays 0. Yahoo's 0.00 in that case is not an estimate. A missing `numberOfAnalysts` keeps the figures. Rows stored by earlier versions have a NULL `period_end` until the next enrichment. Rows of instruments that Yahoo no longer quotes keep a NULL `period_end`.
- `news_articles` is unique on the `url` column (a unique constraint without a chosen name: PostgreSQL calls it `news_articles_url_key`), allowing the idempotent upsert `ON CONFLICT (url) DO UPDATE`. Three additional indexes cover `(asset_id, published_at)`, `published_at` (global feed), and `provider` (stats by source). Migration 010 asks TimescaleDB for a 90-day retention policy, which only applies to a hypertable: `news_articles` is a standard table, so **nothing purges old articles today**.
- `provider_health_log` is a **TimescaleDB hypertable** with automatic 30-day retention. Composite primary key `(id, checked_at)` imposed by TimescaleDB (the partitioning column must be in the PK). Index `(provider_name, checked_at)` and `(status)`. Each row represents a value check; `check_type` is `canary`, `realtime` or `consensus`.
- `provider_health_daily` contains a daily aggregate per provider, with unique constraint `uq_provider_health_daily(provider_name, date)`. Columns: counters by status, success rate, average latency, canary result, and `is_healthy` flag.
- `provider_alerts` stores alerts with index `(provider_name, is_resolved)` and `(severity, is_resolved)`. Two alert types are raised today, `canary_failed` and `high_outlier_rate`; `consecutive_nulls` and `latency_spike` are named in the schema but no code raises them. Canary alerts are auto-resolved when all checks pass.
- `macro_rates_cache` keeps the series read from FRED, unique by `(series_id, observation_date)`.
- `macro_observations` keeps the monthly and quarterly indicators of Eurostat and the monthly 3-month rates and 10-year government bond yields of the OECD (source `oecd`, indicators `rate_3m` and `rate_10y`, the same areas) and the monthly SONIA of the Bank of England (source `boe`, indicator `rate_on`, `geo` `GBR`), one row per `(source, indicator, geo, period)`; a period is dated by its first day (`2026-Q2` is `2026-04-01`) and a revision of the source replaces the value of its period. `status` keeps the flag of the source (`e` for an estimate). `macro_series_loads` records the last refresh of each series.
- `xbrl_facts` keeps the facts of the XBRL filings of the SEC, one row per `(cik, taxonomy, concept, unit, period_end, duration_days)`: a period is its end and its length in days (0 for a balance at a date). Only the value of the latest filing is kept (`accession`, `form`, `filed` name it), so that a restatement replaces the first figure. They are kept apart from `financial_statements` (Yahoo) to compare the two sources. `sec_company_loads` records the last reading of each company.
- `yield_curve_points` keeps the daily yield curves of the US Treasury (par curve since 1990, real curve since 2003), one row per `(source, curve, rate_date, tenor)`: the rate is a ratio (a real yield may be negative), `tenor` a code (`1M`, `6W`, `10Y`) and `tenor_months` its length, to sort a curve. A maturity not published on a day has no row; a file read again replaces the rates of its days. The index `ix_yield_curve_points_tenor` `(source, curve, tenor, rate_date)` serves the history of one maturity. `yield_curve_loads` records the last reading of each year of a curve.
- `cot_weeks` keeps the lines of the Commitments of Traders reports of the CFTC (`legacy` since 1986, `tff` and `disaggregated` since June 2006), one row per `(report, market_code, report_date)`: the market is its CFTC contract market code (`13874A`, `20974+`, `001602`), which stays when the name changes; `market_name` is the name of that week, with `contract_units` and `open_interest`. `cot_positions` holds the positions of each type of trader of a line, in contracts (`long`, `short`, and `spreading` for the types that have it; a non-reportable position may be negative in the Legacy history); its rows go with their line (`ON DELETE CASCADE`), so a file read again replaces its years. The index `ix_cot_weeks_report_date` `(report, report_date)` serves the latest report date and the markets of a date. `cot_loads` records the last reading of each year of a report and the file that held it (`deacot1986_2016.zip` for every year of the Legacy history).
- `esef_filings` keeps the ESEF filings of the index of filings.xbrl.org, one row per `fxo_id` (`529900S21EQ1BO4ESM68-2025-12-31-ESEF-FR-0`): the LEI of the company, the period the index gives the filing (`listed_period_end`, which can be wrong), its country, the links of its xBRL-JSON, viewer, report and package, its counts of errors, warnings and inconsistencies, and what its last reading found: `read_status` (`read`, `refused` with `read_reason`, or `missing` when there is no xBRL-JSON; checked by `ck_esef_filings_read_status`), `report_end` (the last day of the latest period of its facts: the true period of the filing) and its counts of facts, breakdowns left out and conflicts dropped. `esef_facts` holds one value per `(lei, taxonomy, concept, unit, period_end, duration_days)`: `taxonomy` is the prefix of the concept in the filing (`ifrs-full`, or an extension of the company such as `tot`), a period is its last day and its length in days (0 for a balance), and the value is the one of the latest filing (`report_end`): a restatement replaces the earlier value, an older filing read again does not. `fxo_id` names the filing of a value, and the values go with their filing (`ON DELETE CASCADE`). The indexes `ix_esef_filings_lei` `(lei, report_end)` and `ix_esef_facts_fxo_id` serve the filings of a company and the values of a filing. `esef_entity_loads` records the last reading of the filings of each company.
- `usage_logs` holds one row per API request, with indexes on `created_at` alone and combined with `endpoint`, `api_key_id` and `provider_used` (see [Cache And Logging](../ARCHITECTURE.md#cache-and-logging)).
- Two objects exist in the database without an ORM model: the `index_constituents` table (migration 003), which no code reads or writes — index constituents are fetched and kept in Redis — and the `fundamentals_v2` view (migration 002).

## Identity Resolution

`DatabaseService.get_asset_context()` is the central point for resolving an asset. It returns:

- `asset`: the ORM instrument.
- `listing`: the selected listing.
- `details`: the API profile ready to be exposed.
- `mappings`: the applicable active provider mappings, as a dictionary keyed by the provider name in lower case. A mapping attached to the selected listing replaces the instrument-wide mapping of the same provider.

Main rules:

- An ISIN search favors the corresponding instrument, then chooses a preferred listing.
- A ticker-only search is ambiguous: the active listings bearing the ticker are ranked, in this order: a stock before an ETF or a fund, a listing in USD before the others, a listing whose `source` is `import_assets` before the others (the value written by the legacy row-by-row import; the current importer writes `csv_import`, so this criterion no longer separates the listings of a catalogue), the primary listing before the secondary ones.
- The `exchange` and `currency` parameters explicitly narrow the search to a specific listing.
- When no listing matches, the instrument is searched by its own (legacy) ticker or official symbol, then by the ticker without its suffix (`AIR.PA` then `AIR`) — only when a listing carrying that ticker is on the place the suffix names (see below).
- Missing profile fields can be completed, but existing values are not overwritten.
- Enrichment checks ISIN and `quote_type` compatibility to avoid injecting stock metadata into a homonymous ETF.

This logic notably fixes cases where `TSLA` could refer to Tesla Inc. or an ETP/ETF bearing the same ticker.

**A suffix names a place** (`database/ticker_suffix.py`). The bare symbol is not an identity: `AIR` is Airbus in Paris and AAR Corp in New York, and `MC` is Moelis in New York (listed as `17M` in EUR) and LVMH in Paris. The ticker and the place are checked on the **same** listing: a lookup without the suffix takes a listing only when that listing itself carries the bare symbol and is on the place the Yahoo suffix names — its exchange is one of the codes of that place (`.PA`: `XPAR`, `EPA`, `PAR`, `PA`…), or its exchange is empty or unknown and it is quoted in a currency of that place (EUR for `.PA`, GBP or GBX for `.L`). Another listing of an instrument whose own ticker is that symbol, a listing on another known exchange, or a listing in another currency is never taken: `AIR.PA` without an Airbus listing answers `404` instead of AAR Corp, and `MC.PA` without LVMH answers `404` instead of Moelis (`17M`). When several companies genuinely share the bare symbol on that place (`SAN` in EUR is Sanofi and Banco Santander), they are ranked in the same deterministic order across the identity lookup, the price series, `DCFService` and `NewsService`: first an active listing, then the listing whose verified `YahooFinance` symbol (`historical/yahoo_symbols.py`) equals the requested ticker, then a listing whose recorded exchange is that place before one whose exchange is unknown, then the listing whose ISIN starts with a country of the place (`FR` for `.PA`, `ES` for `.MC`, `GB`/`JE`/`GG`/`IM` for `.L` — a tie-break only, so Airbus keeps `NL` in Paris), then `is_primary` and the listing `id`, logging a warning with both ISINs when none of the criteria before `is_primary` separates two companies. A suffix that names no exchange (`BRK.B` is a share class) gives no lookup without it.

Prices follow a second, simpler rule, written once in `database/price_series.py` (`resolve_price_series` and its asynchronous twin): every API path that reads or writes `prices_eod` uses it, so a ticker cannot designate one listing when prices are written and another when they are read. For the requested ticker as typed, it takes the listing bearing that ticker — the primary one first, then by currency and exchange in alphabetical order — and otherwise the preferred listing of the instrument whose own ticker it is. When that finds nothing and the ticker carries a place suffix, it looks up the bare symbol on that place using the shared place and homonym rules above (the listing itself must carry the bare symbol on that place, ranked active first, then by verified `YahooFinance` symbol, recorded exchange, ISIN country of the place, `is_primary` and `id`). `currency` and `exchange` narrow the choice, and `isin` keeps the listings of one instrument only — a bare ticker may belong to several instruments (`NEM` is Newmont and Nemetschek), which the currency alone does not always tell apart; with `isin`, the fallback to the ticker without its suffix also stays within that instrument. `GET /eod` and `GET /ticker/{symbol}/history` return the `listing` they read (`ticker`, `isin`, `currency`, `exchange`). An instrument without any listing has no price series.

The two rules can therefore choose different listings for the same bare ticker: `/fundamental` prefers the USD listing, the price routes the primary listing. Passing `currency` or `exchange` removes the ambiguity between the listings of one instrument in both; `isin` (price routes) or an ISIN search (`/fundamental`) removes it between instruments.
