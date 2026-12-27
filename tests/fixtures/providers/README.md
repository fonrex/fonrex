# Provider page fixtures

Each `<provider>_<ticker>.html` file is an extract of a **real page**, captured on the date
recorded in the matching `.json` file. The extract was reduced automatically to the smallest
document for which the provider's parser returns exactly the same result as on the full page,
plus the markup of the values the parser should read but currently does not.

The `.json` file holds:

- `expected`: what the parser returns today and what the page really displays — asserted as is;
- `known_gaps`: values displayed on the page that the parser misses or gets wrong. Each one is a
  strict `xfail` in `tests/test_provider_real_pages.py`: fixing the parser makes the test
  "unexpectedly pass", which is the signal to move the field to `expected`.

Only short extracts are stored (labels and figures), never a full page.

`search/` holds real search API responses used to test result selection.

`morningstar/` holds real answers of the JSON services of Morningstar (screener, overview,
company profile, trading information), the long business descriptions cut to their first sentence.

`msn/` holds real answers of the QuoteSummary service of MSN Finance, reduced to the quote, the
key metrics and the sector of the company (annual statements, estimates and related stocks removed).

`yahoo/` holds real answers of Yahoo as `yfinance` returns them (`Ticker.info`), captured on
2026-12-27, without the description, the address and the officers of the company: the keys and
the units are Yahoo's own (`dividendYield` in percent).

The `*_news.html` files are extracts of the news pages read by `news/providers/` (an HTML comment
at the top gives the page and the date of the capture); the values they hold are asserted in
`tests/test_news_service.py`. The `search/investing_*_isin.json` answers of the search of the site
(`pd-instruments`) keep the fields the code reads, without the prices.

To refresh a fixture after a site changes its markup, capture the page again, reduce it the same
way and update the `.json` file with the values displayed on the page that day.
