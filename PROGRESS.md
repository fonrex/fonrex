# Progress & Multi-Session Handoff

## Current State

- **Verification**: `make fast` (rapid static & guard loop) and `make ci` (full quality gate after any harness or code change)
- **Active focus**: Statements: the follow-ups of phase 3 of issue #70, branch `feat/statements-phase-3-follow-ups` (see Active / Multi-Session Work below)

## Active / Multi-Session Work

- **Provider API resilience**: Recent releases added Dylan JSON API fallbacks for WallStreetJournal (`#51`), MarketWatch (`#50`), and Barron's (`#52`), and QuoteSummary support for MSN (`#55`). Remaining anti-bot blocked providers rely on `FONREX_PROXY_URL` (Fonrex Relay in development).
- **Risk metrics (`GET /risk/{ticker}`), phase 1**: computed in Fonrex (numpy), with no new dependency. Branch `feat/risk-metrics-engine`, one commit per step, one pull request after step 4. FinanceToolkit is not a dependency: its figures served once as reference values (`tests/test_risk_metrics.py`).
  1. Done: pure engine `risk/metrics.py` (volatility, drawdown, historical and Gaussian VaR/CVaR, Calmar, Sharpe, Sortino).
  2. Done: OECD 3-month rates (`financials/providers/oecd.py`, `macro/short_rates.py`, `scripts/load_short_rates.py`), stored monthly in `macro_observations` (source `oecd`, indicator `rate_3m`). Seen in the answer of 2026-11-20: the euro area is `EA20`; most areas run to the month before last, `JPN` one month less, and **`GBR` stops in 2026-02** — the repository must not carry it over for long (a source for GBP, such as SONIA of the Bank of England, is a later step).
  3. Done: `macro/risk_free_rates.py` — USD from the Treasury `3M` (a rate carried 7 days at most), other currencies from the OECD area of the currency (a month carried 3 months at most), `GBX` read as `GBP`; no rate and the reason for a currency without source or a day beyond the bounds (never `DCF_RISK_FREE_RATE`). GBP has no rate after May 2026 until another source is added.
  4. Done: `GET /risk/{ticker}` (`risk/service.py`, `routers/risk.py`, `schemas/risk.py`; OECD registered in `SPECIALIZED_PROVIDER_SPECS`). Phase 1 complete: open the pull request of the branch.
  Review fixes: the OECD rows are inserted 3,000 at a time (9 columns: under the 32,767 parameters asyncpg takes; 5,000 failed on the first reading of the whole history); an answer without the rate of a currency that has a source is not cached; an ingestion drops the `risk:` entries of the ticker. Copilot review: one price basis per window (`adj_close` only when every bar has one, else `close` and a warning); the OECD is not asked again for `OECD_RETRY_MINUTES` after a failure; `/risk` answers 503 when `db_available` is false; the confidence is written in full in the cache key.
  Follow-ups of phase 1, branch `feat/risk-phase-1-follow-ups` (one pull request, one commit per step):
  1. Done: the FinanceToolkit reference figures matched within 1e-15 in absolute terms (`tests/test_risk_metrics.py`; one unit of the last place on a drawdown of -0.038 is already a relative gap above 1e-15).
  2. Done: the series of the OECD across the end of the LIBOR, checked on 2026-11-25: `EA20` is the monthly mean of the 3-month Euribor (so the ECB is not read), `CHE` follows the SARON with no break.
  3. Done: GBP from the monthly SONIA of the Bank of England (`financials/providers/boe.py`, series `IUMASOIA`, since 1997), kept by `ShortRates` with `SONIA_SERIES` (source `boe`, indicator `rate_on`, `geo` `GBR`; `BOE_REFRESH_HOURS`, `BOE_RETRY_MINUTES`); `scripts/load_short_rates.py` reads both sources (`--source` for one).
  4. Done: the `fonrex_risk` OpenBB widget (`GET /openbb/risk/{ticker}`, in the Factors tab of the EU Markets app) and the `FONREX_RISK` formula of the Sheets connector.
  Later: the pages of the documentation site (EN/FR/ZH) for `/risk`, its widget, its formula and the new settings (separate repository).
- **DCF risk-free rate by currency, phase 2 of issue #70**: merged in #76 (the DCF discounts with the 10-year rate of its currency: ECB, FRED, Treasury curve, then the OECD `IRLT`; `DCF_RISK_FREE_RATE` only without source). Tick 2.1 and 2.2 on issue #70 if not done.
  Later: the pages of the documentation site (EN/FR/ZH) for the DCF rate sources, the new source codes and the warning (separate repository).
- **Statements: the missing lines, phase 3 of issue #70**: merged in #78 (migration 030: `total_current_assets`, `total_current_liabilities`, `ppe_net`, `accounts_payable`, `income_before_tax`; the SEC/ESEF mapping; the Yahoo enricher; `scripts/load_sec.py --force` and `scripts/statements_coverage.py`, report on #78). Decisions (to write on the issue): D1 IFRS current assets and liabilities other than held for sale when the total is not tagged (Airbus, Pernod Ricard); D2 net PPE, else the total with the right-of-use assets (IFRS 16) or the finance leases (US GAAP); D3 payables to suppliers first, never with the accrued liabilities; D4 only published facts: an income before tax not tagged (Airbus, TotalEnergies, Pernod Ricard) stays `null`, a computed one is a decision of phase 4; D5 Yahoo's signs kept (repurchases negative, like the capex); D6 the short-term investments left out when Yahoo's cash already holds them. Tick 3.1 to 3.4 on issue #70.
  Follow-ups of phase 3, branch `feat/statements-phase-3-follow-ups` (one pull request, one commit per step; every new SEC concept before the SEC fixtures are captured again, and a single `load_sec.py --force`):
  1. Done: this list.
  2. Done: the IFRS concepts of the existing columns, the narrow line first: the trade receivables (`CurrentTradeReceivables`, then the trade and other receivables) and the depreciation of the cash flow statement (`AdjustmentsForDepreciationAndAmortisationExpense`), tested on the real ESEF filings. Decisions (to write on the issue): D7 never the depreciation that adds the impairment losses (TotalEnergies, Novo Nordisk stay `null`); D8 the trade receivables before the trade and other receivables; D9 the total liabilities as equity and liabilities less equity, D10 the SG&A of IFRS as selling plus administrative expenses: sums, so left to phase 4 as derived figures; D11 `NoncurrentPortionOfOtherNoncurrentBorrowings` not read as the long-term debt (other borrowings only).
  3. The narrower US GAAP lines (payables, receivables, long-term debt, repurchases), checked on a sample of `companyfacts` downloaded outside the tests.
  4. The SEC fixtures captured again with the new concepts (facts filed up to 2026-10-16, so that the figures tested stay the same), and the lines of migration 030 tested on them.
  5. Done: an unclassified balance sheet (bank, insurer, presentation by liquidity) told apart from a missing line, without Yahoo's sector: `FiscalYear.classified_balance_sheet` (`financials/xbrl_mapping.py`, from `BALANCE_PRESENTATION_CONCEPTS`, now in `MAPPED_CONCEPTS`; guessed from the stored lines for Yahoo in `financials/fiscal_years.py`), and a third table in `scripts/statements_coverage.py`. The reduced SEC fixtures hold no current or non-current total: Apple, SAP and Novartis read `False` there until step 4 captures them again (JPMorgan's `False` is right).
  6. The SEC read again once on an instance, the coverage measured, and the new lines added to `COMPARED` / `NOT_COMPARED` / `ESEF_NOT_COMPARED` of `financials/sec_check.py` as their agreement with Yahoo shows.
  7. `make ci`, the pull request with the coverage report before and after.
  Next: step 3 (a sample of `companyfacts` downloaded by hand), then step 4.
  Later, outside this branch: open separate issues for the 24 enrichments of 1,324 whose statements were not written (a numeric overflow, `uq_financial_statement` conflicts); run the full Yahoo enrichment after them; in phase 4, watch a line read from another concept from one year to the next (`Figure.concept`) and the sign of `stock_repurchases` (negative from Yahoo, positive from the SEC); the pages of the documentation site (EN/FR/ZH) for the new fields.
- **News of ZoneBourse, Boursorama and Investing.com, issue #68**: branch `fix/news-provider-mappings`, rebased on `main` after #84 (`git rebase --onto origin/main`); open one pull request that closes #68. One commit per step:
  1. Done: `NewsService` stores the quote page a provider finds by its search (`remember_mapping`, `asset_mappings` row of the listing, never over a `manual` one); a provider whose page belongs to one place (`mapping_scope = "listing"`) never reads the mapping of another listing.
  2. Done: ZoneBourse — `/actualite/` (singular), `table#newsScreener`, page found by `ZoneBourseProvider.resolve_page_url`.
  3. Done: Boursorama — `/cours/actualites/<symbol>/`, `div.c-list-details-news` (dates of Paris), search filtered on shares/trackers and chosen by symbol and place; `get_financials` takes `isin` and `provider_url`.
  4. Done: Investing.com — `mapping_key = "investing"`, `pd-instruments` search (ISIN), contributors and French edition.
  5. Done: coverage floors and documentation.
  6. Done: ZoneBourse finds an ETF by its ISIN (second quick search with `type=""`, share or ETF pages only), for `/fundamental`.
  7. Done: a page found by a search is stored only once its news page answered (403, 404, 500, Cloudflare: nothing written, searched again).
  8. Done: Copilot review of #85 — `/fundamental` gives a provider taking `provider_url` the page of the mapping and the ticker of the listing (`AZN.ST` no longer gets the GBP price of the page); Boursorama reads `LSE Intl` as a London place; migration 031 keeps one mapping of no listing per asset and provider (`uq_asset_mappings_asset_provider`), and a request whose insert lost the race updates the row of the other. Still to run: `make test-db` (Docker was unavailable).
  Decisions: the fallback of #84 on the mapping of another listing is kept for the pages of a company (ZoneBourse, Investing.com, Google Finance), never for Boursorama, whose page belongs to one place; the mapping is stored from `/news` only (`/fundamental` reads it); ZoneBourse and Boursorama ETFs have no news tab and are not followed by the news; the `pd-instruments` search comes after the two former Investing searches.
  Later: the pages of the documentation site (EN/FR/ZH) for the news providers and the stored mappings (separate repository); Investing.com still answers 403 to a server without `FONREX_PROXY_URL` (#69).
- **News providers refused, issue #69**: branch `fix/news-refused-providers`, pull request #86 (rebased on `main` after #85).
  1. Done: `FONREX_PROXY_PROVIDERS` accepts the name of a site for its fundamentals and its news provider (`financials/providers/base.py`).
  2. Done: `MSNFinanceNewsProvider` reads `csautosuggest` then `MSN/Feed/me`, keeping the cards tagged with the `SecId`; tests and documents rewritten.
  3. Done: MarketWatch (page without `/news`, time from `data-timestamp`, source and author) and Investing.com (session headers of `InvestingProvider`, source of a contributor) are `requires_proxy_by_default`.
  4. Done: `NEWS_PROVIDERS` (`settings.env_csv_subset`), the proxy-only providers skipped without proxy, and a pause of 30 minutes with one warning after three refusals (HTTP 401/403); floors of `settings.py` and `financials/providers/base.py` raised to 100.
  5. Done: review of #86 — the refusal of a call is kept in a context variable of `financials/providers/base.py` (`note_refusal`, `last_refusal_status()`), not on the provider instance shared by the concurrent requests of the single `NewsService`; MarketWatch keeps the space between `by` and an author written in a link; `NEWS_DEDUP_SIMILARITY` is read once when the service starts. Still to run: `make test-db` (no SQL changed).
  Later: `MsnProvider._search_id` still takes the first autosuggest entry: choose it with `select_listing` (separate branch), then give `MSNFinanceNewsProvider` `mapping_key = "msn"` so that it reads the `/fi-<id>` of the `Msn` mapping; a call that sends no request (no page, no ticker) should not end a series of refusals.
- **Module quality & coverage**: See the health summary in [docs/testing-and-quality.md](docs/testing-and-quality.md#module-quality-and-health-scores) and exact per-module floors in `scripts/check_coverage_distribution.py`.

## Next Steps

1. Raise the coverage floor of `monitoring/canary_monitor.py` in `scripts/check_coverage_distribution.py`.
2. Add direct unit tests for historical gap detection (`historical/ingestion_service.py`) and DCF weighted consensus (`valuation/dcf_service.py`).
3. Route the remaining direct HTTP clients (`macro/fred_service.py`, `macro/ecb_service.py`, `macro/eurostat_service.py`, `macro/fx_rates.py`, `factors/french_library.py`) through `financials/providers/base.py` (see Known Limits in `ARCHITECTURE.md`).
4. Add a retention purge or hypertable policy for `news_articles` (currently unbounded).

## Blockers / Notes

- Database integration tests (`tests/test_timescale_integration.py`) require Docker (`make test-db` or `FONREX_TEST_DATABASE_URL`).
- Do not lower any coverage floor in `scripts/check_coverage_distribution.py` or `pyproject.toml`; only raise floors as coverage improves.
