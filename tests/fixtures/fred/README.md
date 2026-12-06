# FRED: GNP implicit price deflator

The annual implicit price deflator of the US gross national product, series
`A001RD3A086NBEA` of FRED (index 2017 = 100, from 1929, published by the BEA), read
as CSV without key. Tests read these files: no test reaches FRED.

```
https://fred.stlouisfed.org/graph/fredgraph.csv?id=A001RD3A086NBEA&cosd=1929-01-01
```

| File | What it shows |
|---|---|
| `gnp_deflator.csv` | The whole answer, captured on 2026-12-05 with the command below (raw bytes, `\n` line ends): the header `observation_date,A001RD3A086NBEA` and the 97 years from 1929 to 2025 |
| `gnp_deflator_reduced.csv` | Seven rows of the same answer, read earlier that day through a web fetch: the first three years (1929 to 1931), 1968 (the base year of Ohlson's index) and the last three (2023 to 2025). A test checks that they are those of the whole answer; the test of `scripts/load_short_rates.py` on PostgreSQL reads them |

```bash
curl -s -o tests/fixtures/fred/gnp_deflator.csv \
  "https://fred.stlouisfed.org/graph/fredgraph.csv?id=A001RD3A086NBEA&cosd=1929-01-01"
```

What the answer showed:

- the date column is `observation_date` (FRED wrote `DATE` before 2025);
- a year is dated by its first day; the last year of the answer read on 2026-12-05 is 2025
  (the BEA publishes a year some nine months after its end);
- 2017 is 100.000 (the base of FRED), 1968 is 18.246, 2025 is 128.801: on a 1968 base,
  2025 is about 706;
- the index fell in 7 years (1930 to 1933 among them): the order of the values is not
  checked.
