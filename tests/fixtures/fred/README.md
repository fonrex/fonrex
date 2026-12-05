# FRED: GNP implicit price deflator

The annual implicit price deflator of the US gross national product, series
`A001RD3A086NBEA` of FRED (index 2017 = 100, from 1929, published by the BEA), read
as CSV without key. Tests read these files: no test reaches FRED.

```
https://fred.stlouisfed.org/graph/fredgraph.csv?id=A001RD3A086NBEA&cosd=1929-01-01
```

| File | What it shows |
|---|---|
| `gnp_deflator_reduced.csv` | Rows of the answer read on 2026-12-05 through a web fetch (not a capture of the raw bytes): the header `observation_date,A001RD3A086NBEA`, the first three years (1929 to 1931), 1968 (the base year of Ohlson's index) and the last three (2023 to 2025). The values are those FRED published that day; the other years are left out |

To be captured again in full from an instance (the raw bytes, line ends kept), then
the test of the whole series added beside the reduced one:

```bash
curl -s -o tests/fixtures/fred/gnp_deflator.csv \
  "https://fred.stlouisfed.org/graph/fredgraph.csv?id=A001RD3A086NBEA&cosd=1929-01-01"
```

What the answer showed:

- the date column is `observation_date` (FRED wrote `DATE` before 2025);
- a year is dated by its first day; the year 2025 was published on 2026-12-05;
- 1968 is 18.246, 2025 is 128.801: on a 1968 base, 2025 is about 706.
