"""Unit tests for OpenBB Workspace adapters and formatters."""

from datetime import date, datetime
from decimal import Decimal

from integrations.openbb.adapters import (
    format_batch_quotes_table,
    format_candlestick_chart,
    format_dcf_compare_table,
    format_dcf_sensitivity_table,
    format_dcf_table,
    format_etf_details_table,
    format_factor_exposure_table,
    format_factor_returns_chart,
    format_fundamentals_deep_table,
    format_fundamentals_table,
    format_indicator_chart,
    format_macro_rates_metric,
    format_quote_metric,
    format_ratios_table,
    format_risk_table,
    format_scores_table,
    format_technical_chart_overlay,
    format_technical_multi_chart,
)


def test_format_quote_metric():
    quote_data = {
        "ticker": "AAPL",
        "price": Decimal("150.25"),
        "change": Decimal("1.50"),
        "change_pct": Decimal("1.01"),
        "volume": 55000000,
        "high": Decimal("151.00"),
        "low": Decimal("149.00"),
        "previous_close": Decimal("148.75"),
    }
    metrics = format_quote_metric(quote_data)
    assert isinstance(metrics, list)
    assert len(metrics) >= 1

    primary = metrics[0]
    assert primary["label"] == "AAPL Price"
    assert primary["value"] == 150.25
    assert primary["delta"] == 1.01

    labels = {m["label"] for m in metrics}
    assert "Change" in labels
    assert "Previous Close" in labels
    for m in metrics:
        assert "label" in m
        assert "value" in m
        assert "delta" in m


def test_format_macro_rates_metric():
    macro_data = {
        "risk_free_rate": {
            "series_id": "DGS10",
            "label": "10-Year Treasury Constant Maturity Rate",
            # /macro/rates gives the rate as a ratio: 0.0425 for 4.25 %.
            "value": Decimal("0.0425"),
            "unit": "ratio",
            "observation_date": date(2026, 9, 25),
        }
    }
    metrics = format_macro_rates_metric(macro_data)
    assert isinstance(metrics, list)
    assert len(metrics) == 1
    item = metrics[0]
    assert item["label"] == "US 10Y Treasury (2026-09-25)"
    assert item["value"] == "4.25%"
    assert item["delta"] is None


def test_the_10_year_rate_of_the_treasury_curve_is_the_same_card():
    macro_data = {
        "rates": [
            {
                "series_id": "treasury:nominal:10Y",
                "label": "10-Year Treasury Par Yield (US Treasury)",
                "value": Decimal("0.0509"),
                "unit": "ratio",
                "observation_date": date(2026, 10, 16),
                "freshness": "cached",
                "source": "treasury",
            }
        ]
    }
    (card,) = format_macro_rates_metric(macro_data)
    assert (card["label"], card["value"]) == ("US 10Y Treasury (2026-10-16)", "5.09%")


def test_format_candlestick_chart():
    records = [
        {
            "Date": "2026-09-22",
            "Open": 150.0,
            "High": 155.0,
            "Low": 149.0,
            "Close": 154.0,
            "Volume": 1000000,
        },
        {
            "Date": "2026-09-23",
            "Open": 154.0,
            "High": 156.0,
            "Low": 152.0,
            "Close": 153.0,
            "Volume": 1200000,
        },
    ]
    fig = format_candlestick_chart("AAPL", records)
    assert "data" in fig
    assert "layout" in fig
    assert isinstance(fig["data"], list)
    assert len(fig["data"]) == 1

    trace = fig["data"][0]
    assert trace["type"] == "candlestick"
    assert trace["name"] == "AAPL"
    assert trace["x"] == ["2026-09-22", "2026-09-23"]
    assert trace["open"] == [150.0, 154.0]
    assert trace["high"] == [155.0, 156.0]
    assert trace["low"] == [149.0, 152.0]
    assert trace["close"] == [154.0, 153.0]
    assert fig["layout"]["xaxis"]["rangeslider"]["visible"] is False


def test_format_indicator_chart():
    series_list = [
        {
            "name": "rsi",
            "values": [
                {"t": datetime(2026, 9, 22, 12, 0), "v": Decimal("45.2")},
                {"t": datetime(2026, 9, 23, 12, 0), "v": Decimal("52.8")},
            ],
        }
    ]
    fig = format_indicator_chart("AAPL", "rsi", series_list)
    assert "data" in fig
    assert "layout" in fig
    assert len(fig["data"]) == 1
    trace = fig["data"][0]
    assert trace["type"] == "scatter"
    assert trace["mode"] == "lines"
    assert trace["y"] == [45.2, 52.8]
    assert "RSI" in fig["layout"]["title"]


def test_format_technical_multi_chart():
    payload = {
        "ticker": "AAPL",
        "indicators": {
            "sma_20": {
                "series": [
                    {
                        "name": "sma_20",
                        "values": [{"t": "2026-09-22", "v": 151.0}],
                    }
                ]
            },
            "ema_50": {
                "series": [
                    {
                        "name": "ema_50",
                        "values": [{"t": "2026-09-22", "v": 148.5}],
                    }
                ]
            },
        },
    }
    fig = format_technical_multi_chart("AAPL", payload)
    assert "data" in fig
    assert len(fig["data"]) == 2
    names = {tr["name"] for tr in fig["data"]}
    assert "sma_20" in names
    assert "ema_50" in names


def test_format_technical_chart_overlay():
    chart_payload = {
        "ticker": "AAPL",
        "timestamps": ["2026-09-22", "2026-09-23"],
        "ohlcv": {
            "open": [150.0, 152.0],
            "high": [153.0, 155.0],
            "low": [149.0, 151.0],
            "close": [152.0, 154.0],
            "volume": [1000, 2000],
        },
        "indicators": {
            "sma_20": [151.0, 153.0],
        },
    }
    fig = format_technical_chart_overlay("AAPL", chart_payload)
    assert "data" in fig
    assert len(fig["data"]) == 2
    assert fig["data"][0]["type"] == "candlestick"
    assert fig["data"][1]["type"] == "scatter"


def test_format_fundamentals_table():
    eodhd_data = {
        "General": {
            "Code": "AAPL",
            "Name": "Apple Inc",
            "Sector": "Technology",
        },
        "Highlights": {
            "MarketCapitalization": 3000000000000,
            "PERatio": 28.5,
        },
        "Valuation": {
            "TrailingPE": 28.5,
            "ForwardPE": 25.2,
        },
    }
    rows = format_fundamentals_table(eodhd_data)
    assert isinstance(rows, list)
    assert len(rows) > 0
    for r in rows:
        assert "category" in r
        assert "metric" in r
        assert "value" in r

    categories = {r["category"] for r in rows}
    assert "General" in categories
    assert "Highlights" in categories
    assert "Valuation" in categories


def test_format_fundamentals_deep_table():
    deep_data = {
        "analyst_ratings": {
            "target_price": 200.0,
            "recommendation": "buy",
        },
        "meta": {"source": "yfinance"},
    }
    rows = format_fundamentals_deep_table(deep_data)
    assert isinstance(rows, list)
    assert len(rows) == 2
    fields = {r["field"] for r in rows}
    assert "target_price" in fields
    assert "recommendation" in fields


def test_format_dcf_table():
    dcf_data = {
        "ticker": "AAPL",
        "currency": "USD",
        "current_price": Decimal("150.00"),
        "consensus_value": Decimal("175.50"),
        "consensus_upside_pct": Decimal("17.00"),
        "models": {
            "fcf": {
                "model_name": "Free Cash Flow to Firm",
                "intrinsic_value_per_share": Decimal("180.00"),
                "upside_pct": Decimal("20.00"),
                "terminal_value": Decimal("500000000000"),
            }
        },
        "wacc": {
            "wacc": Decimal("0.0825"),
            "cost_of_equity": Decimal("0.0910"),
            "cost_of_debt": Decimal("0.0400"),
            "beta_used": Decimal("1.15"),
        },
    }
    rows = format_dcf_table(dcf_data)
    assert isinstance(rows, list)
    metrics = {r["metric"] for r in rows}
    assert "Current Price" in metrics
    assert "Consensus Fair Value" in metrics
    assert "Free Cash Flow to Firm — Intrinsic Value" in metrics


def test_format_dcf_compare_table():
    dcf_data = {
        "ticker": "AAPL",
        "currency": "USD",
        "current_price": 150.0,
        "models": {
            "fcf": {
                "model_name": "Free Cash Flow",
                "intrinsic_value_per_share": 180.0,
                "upside_pct": 20.0,
            },
            "eps": {
                "model_name": "EPS Growth",
                "intrinsic_value_per_share": 165.0,
                "upside_pct": 10.0,
            },
        },
    }
    rows = format_dcf_compare_table(dcf_data)
    assert isinstance(rows, list)
    assert len(rows) == 2
    assert rows[0]["model_name"] == "Free Cash Flow"
    assert rows[0]["intrinsic_value"] == 180.0
    assert rows[1]["model_name"] == "EPS Growth"


def test_format_dcf_sensitivity_table():
    sensitivity_data = {
        "ticker": "AAPL",
        "model": "fcf",
        "matrix": [
            [
                {
                    "wacc": Decimal("0.08"),
                    "terminal_growth": Decimal("0.02"),
                    "intrinsic_value": Decimal("175.25"),
                    "upside_pct": Decimal("16.83"),
                },
                {
                    "wacc": Decimal("0.08"),
                    "terminal_growth": Decimal("0.03"),
                    "intrinsic_value": Decimal("190.50"),
                    "upside_pct": Decimal("27.00"),
                },
            ]
        ],
    }
    rows = format_dcf_sensitivity_table(sensitivity_data)
    assert isinstance(rows, list)
    assert len(rows) == 2
    assert rows[0]["wacc"] == "8.0%"
    assert rows[0]["terminal_growth"] == "2.0%"
    assert rows[0]["intrinsic_value"] == 175.25
    assert rows[0]["upside_pct"] == 16.83


def test_format_batch_quotes_table():
    batch_dict = {
        "AAPL": {
            "data": {"close": 150.0, "change": 1.5, "change_pct": 1.01, "volume": 1000},
            "is_realtime": True,
            "source": "tradingview",
        },
        "MSFT": None,
    }
    rows = format_batch_quotes_table(batch_dict)
    assert isinstance(rows, list)
    assert len(rows) == 2
    aapl = next(r for r in rows if r["ticker"] == "AAPL")
    assert aapl["price"] == 150.0
    assert aapl["is_realtime"] is True
    msft = next(r for r in rows if r["ticker"] == "MSFT")
    assert msft["price"] is None
    assert msft["source"] == "unavailable"


def test_format_etf_details_table():
    etf_data = {
        "isin": "IE00B4L5Y983",
        "name": "iShares Core MSCI World UCITS ETF",
        "net_expense_ratio": Decimal("0.0020"),
        "total_net_assets": Decimal("50000000000"),
        "domicile": "Ireland",
    }
    rows = format_etf_details_table(etf_data)
    assert isinstance(rows, list)
    assert len(rows) >= 4
    metrics = {r["metric"]: r["value"] for r in rows}
    assert metrics["ISIN"] == "IE00B4L5Y983"
    assert metrics["Domicile"] == "Ireland"


def test_a_series_without_value_shows_not_available():
    (card,) = format_macro_rates_metric({"rates": [{"series_id": "DGS10", "value": None}]})
    assert card == {"label": "US 10Y Treasury", "value": "N/A", "delta": None}


def _exposure(frequency="monthly", **extra):
    return {
        "frequency": frequency,
        "start": "2021-09-30",
        "end": "2026-08-31",
        "periods": 60,
        "alpha": {"value": 0.001, "std_error": 0.002, "t_stat": 0.5, "annualized": 0.012},
        "betas": {
            "MKT_RF": {"value": 1.23456, "std_error": 0.1, "t_stat": 12.3456},
            "XYZ": {"value": 0.5, "std_error": 0.25, "t_stat": None},
        },
        "r_squared": 0.61234,
        "adj_r_squared": 0.6,
        "residual_volatility": 0.2,
        **extra,
    }


def test_format_factor_exposure_table():
    rows = format_factor_exposure_table(_exposure())

    assert rows[0] == {
        "Coefficient": "Alpha (annualised)",
        "Value": 0.012,
        "Std error": 0.024,  # 0.002 × 12
        "t-stat": 0.5,
    }
    assert rows[1] == {
        "Coefficient": "Market (MKT-RF)",
        "Value": 1.2346,
        "Std error": 0.1,
        "t-stat": 12.35,
    }
    assert rows[2]["Coefficient"] == "XYZ"  # a factor without label keeps its name
    assert rows[2]["t-stat"] is None
    assert [row["Coefficient"] for row in rows[3:6]] == [
        "R²",
        "Adjusted R²",
        "Residual volatility (annualised)",
    ]
    assert rows[3]["Value"] == 0.6123
    assert rows[6] == {
        "Coefficient": "Periods (monthly, 2021-09-30 → 2026-08-31)",
        "Value": 60,
        "Std error": None,
        "t-stat": None,
    }
    assert len(rows) == 7  # no conversion, no warning


def test_format_factor_exposure_table_daily_with_conversion_and_warnings():
    alpha = {"value": 0.0001, "std_error": None, "t_stat": None, "annualized": 0.0252}
    rows = format_factor_exposure_table(
        _exposure("daily", alpha=alpha, converted_from="EUR", warnings=["short", "noisy"])
    )

    assert rows[0]["Std error"] is None
    assert rows[-3]["Value"] == "EUR"
    assert [(row["Coefficient"], row["Value"]) for row in rows[-2:]] == [
        ("Warning", "short"),
        ("Warning", "noisy"),
    ]
    daily = format_factor_exposure_table(_exposure("daily"))
    assert daily[0]["Std error"] == 0.504  # 0.002 × 252


def _risk(**extra):
    return {
        "ticker": "VOD.L",
        "years": 3,
        "start": "2023-11-21",
        "end": "2026-11-20",
        "returns": 756,
        "confidence": 0.95,
        "annualized_return": 0.0812,
        "annualized_volatility": 0.2215,
        "max_drawdown": {
            "value": -0.3104,
            "peak": "2024-02-01",
            "trough": "2024-10-15",
            "recovery": None,
        },
        "calmar_ratio": 0.26159,
        "historical_var": -0.02134,
        "historical_cvar": -0.0312,
        "gaussian_var": -0.0225,
        "gaussian_cvar": -0.0283,
        "sharpe_ratio": 0.18734,
        "sortino_ratio": 0.2561,
        "risk_free_rate": {
            "currency": "GBP",
            "source": "Bank of England, SONIA, monthly mean",
            "mean": 0.04512,
            "first_observation": "2023-11-01",
            "last_observation": "2026-10-01",
            "reason": None,
        },
        "warnings": [],
        **extra,
    }


def test_format_risk_table():
    rows = format_risk_table(_risk())

    assert {row["Metric"]: row["Value"] for row in rows} == {
        "Period": "2023-11-21 → 2026-11-20",
        "Annualised return": "8.12%",
        "Annualised volatility": "22.15%",
        "Maximum drawdown": "-31.04%",
        "Calmar ratio": 0.26,
        "Historical VaR (95.0%)": "-2.13%",
        "Historical CVaR (95.0%)": "-3.12%",
        "Gaussian VaR (95.0%)": "-2.25%",
        "Gaussian CVaR (95.0%)": "-2.83%",
        "Sharpe ratio": 0.19,
        "Sortino ratio": 0.26,
        "Risk-free rate (GBP, mean)": "4.51%",
    }
    details = {row["Metric"]: row["Detail"] for row in rows}
    assert details["Period"] == "756 daily returns over 3 years"
    assert details["Maximum drawdown"] == "Peak 2024-02-01, trough 2024-10-15, not recovered"
    assert details["Sharpe ratio"] is None
    assert details["Risk-free rate (GBP, mean)"] == (
        "Bank of England, SONIA, monthly mean, 2023-11-01 → 2026-10-01"
    )


def test_format_risk_table_without_rate_nor_drawdown_and_with_warnings():
    reason = "no short-term rate source for HKD"
    rows = format_risk_table(
        _risk(
            confidence=0.99,
            annualized_volatility=None,
            max_drawdown=None,
            calmar_ratio=None,
            gaussian_var=None,
            sharpe_ratio=None,
            sortino_ratio=None,
            risk_free_rate={"currency": "HKD", "source": None, "mean": None, "reason": reason},
            warnings=["Sharpe and Sortino not computed: " + reason],
        )
    )
    by_metric = {row["Metric"]: row for row in rows}

    assert by_metric["Annualised volatility"]["Value"] is None
    assert by_metric["Maximum drawdown"] == {
        "Metric": "Maximum drawdown",
        "Value": None,
        "Detail": None,
    }
    assert by_metric["Gaussian VaR (99.0%)"]["Value"] is None
    assert (by_metric["Sharpe ratio"]["Value"], by_metric["Sharpe ratio"]["Detail"]) == (
        None,
        reason,
    )
    assert by_metric["Risk-free rate (HKD, mean)"] == {
        "Metric": "Risk-free rate (HKD, mean)",
        "Value": None,
        "Detail": reason,
    }
    assert rows[-1] == {
        "Metric": "Warning",
        "Value": "Sharpe and Sortino not computed: " + reason,
        "Detail": None,
    }


def test_format_risk_table_ratios_undefined_with_a_rate():
    """With a rate, an empty Sharpe or Sortino is a zero denominator, not a missing rate
    (``risk/metrics.py``): the rate row shows the rate used, the ratios say why."""
    by_metric = {
        row["Metric"]: row
        for row in format_risk_table(_risk(sharpe_ratio=None, sortino_ratio=None))
    }

    assert by_metric["Sharpe ratio"] == {
        "Metric": "Sharpe ratio",
        "Value": None,
        "Detail": "Not defined: the excess returns never vary",
    }
    assert by_metric["Sortino ratio"]["Detail"] == (
        "Not defined: no return below the risk-free rate"
    )
    assert by_metric["Risk-free rate (GBP, mean)"]["Value"] == "4.51%"


def test_format_risk_table_recovered_and_a_rate_without_source_name():
    drawdown = {
        "value": -0.1,
        "peak": "2024-02-01",
        "trough": "2024-03-01",
        "recovery": "2024-06-03",
    }
    rates = {
        "currency": "EUR",
        "source": None,
        "mean": 0.02,
        "first_observation": "2023-11-01",
        "last_observation": "2026-10-01",
        "reason": None,
    }
    by_metric = {
        row["Metric"]: row
        for row in format_risk_table(
            _risk(max_drawdown=drawdown, risk_free_rate=rates, confidence=None)
        )
    }

    assert by_metric["Maximum drawdown"]["Detail"].endswith("recovered 2024-06-03")
    assert by_metric["Risk-free rate (EUR, mean)"]["Detail"] == "2023-11-01 → 2026-10-01"
    assert "Historical VaR (?)" in by_metric


def test_format_factor_returns_chart():
    series = {
        "dataset": "europe_3",
        "label": "Europe 3 factors",
        "factors": ["MKT_RF", "SMB", "RF"],
        "data": [
            {"date": date(2026, 7, 31), "MKT_RF": 0.1, "SMB": 0.02, "RF": 0.003},
            {"date": date(2026, 8, 31), "MKT_RF": -0.1, "RF": 0.003},
        ],
    }

    figure = format_factor_returns_chart(series)

    market, size = figure["data"]
    assert market["name"] == "Market (MKT-RF)"
    assert market["x"] == ["2026-07-31", "2026-08-31"]
    assert market["y"] == [0.1, -0.01]  # 1.1 × 0.9 − 1
    assert (size["x"], size["y"]) == (["2026-07-31"], [0.02])  # a missing value is skipped
    assert figure["layout"]["title"] == "Europe 3 factors — cumulative returns (USD)"
    assert format_factor_returns_chart({"dataset": "us_3"})["data"] == []


def _measure(value, unit="ratio", **extra):
    return {
        "value": value,
        "unit": unit,
        "reason": extra.get("reason"),
        "missing": extra.get("missing", []),
        "sources": extra.get("sources", ["sec"]),
        "mixed_sources": extra.get("mixed_sources", False),
        "derived_inputs": extra.get("derived_inputs", []),
        "warnings": extra.get("warnings", []),
    }


def test_format_ratios_table_marks_the_estimated_years():
    rows = format_ratios_table(
        {
            "years": [
                {
                    "period_end": "2025-12-31",
                    "profitability": {"roe": _measure(0.2)},
                    "valuation": {"pe": _measure(30.05, "times")},
                }
            ],
            "estimates": [
                {
                    "period_end": end,
                    "valuation": {"pe": _measure(28.2, "times", warnings=["EPS in USD"])},
                }
                for end in ("2027-12-31", "2026-12-31")
            ],
        }
    )
    roe, pe = rows
    assert list(pe) == [
        "Family",
        "Ratio",
        "2027-12-31 (est.)",
        "2026-12-31 (est.)",
        "2025-12-31",
        "Note",
    ]
    assert (pe["Note"], roe["Note"]) == ("est.: EPS in USD", None)  # said once
    assert (pe["2026-12-31 (est.)"], pe["2025-12-31"]) == (28.2, 30.05)
    assert roe["2026-12-31 (est.)"] is None


def test_format_ratios_table_one_row_per_ratio_one_column_per_year():
    years = [
        {
            "period_end": "2025-12-31",
            "profitability": {
                "roe": _measure(0.2),
                "effective_tax_rate": _measure(0.25, derived_inputs=["income_before_tax"]),
            },
            "efficiency": {"dso": _measure(54.4432, "days")},
            "valuation": {
                "pe": _measure(None, "times", reason="no_price"),
                "market_cap": _measure(1234567.8, "amount"),
            },
        },
        {
            "period_end": "2024-12-31",
            "profitability": {"roe": _measure(0.18)},
            "efficiency": {"dso": _measure(None, "days", reason="no_previous_year")},
            "valuation": {},
        },
    ]
    rows = format_ratios_table({"years": years})
    by_ratio = {row["Ratio"]: row for row in rows}
    assert by_ratio["roe"] == {
        "Family": "Profitability",
        "Ratio": "roe",
        "2025-12-31": "20.00%",
        "2024-12-31": "18.00%",
        "Note": None,
    }
    assert by_ratio["effective_tax_rate"]["Note"] == "derived: income_before_tax"
    assert by_ratio["dso"]["2025-12-31"] == 54.4
    assert by_ratio["dso"]["2024-12-31"] is None
    assert by_ratio["pe"]["Note"] == "no_price"
    assert by_ratio["market_cap"]["2025-12-31"] == 1234568
    assert format_ratios_table({"years": []}) == []


def test_format_ratios_table_names_the_lines_missing_and_two_sources():
    years = [
        {
            "period_end": "2025-12-31",
            "solvency": {
                "debt_to_equity": _measure(
                    None, "times", reason="line_not_published", missing=["total_debt"]
                ),
                "debt_to_assets": _measure(0.3, mixed_sources=True, sources=["esef", "yahoo"]),
            },
        }
    ]
    by_ratio = {row["Ratio"]: row for row in format_ratios_table({"years": years})}
    assert by_ratio["debt_to_equity"]["Note"] == "line_not_published: total_debt"
    assert by_ratio["debt_to_assets"]["Note"] == "sources: esef, yahoo"


def test_format_scores_table_scores_then_their_components():
    def score(value, zone=None, probability=None, reason=None, components=None, notes=()):
        return {
            "model": "m",
            "value": value,
            "zone": zone,
            "probability": probability,
            "reason": reason,
            "components": components or {},
            "notes": list(notes),
        }

    years = [
        {
            "period_end": "2025-12-31",
            "piotroski": score(8, components={"roa_positive": _measure(1, "flag")}),
            "altman_z_double_prime": score(3.44842, zone="safe"),
            "altman_z_original": score(None, reason="missing_components"),
            "beneish": score(-2.5347, zone="unlikely_manipulator"),
            "ohlson": score(-3.2888, probability=0.03596, notes=("size: in US dollars",)),
        }
    ]
    rows = format_scores_table({"years": years})
    assert rows[0] == {"Score": "Piotroski F-score", "2025-12-31": 8, "Zone": None, "Note": None}
    assert rows[1] == {"Score": "  · roa_positive", "2025-12-31": 1, "Zone": None, "Note": None}
    by_score = {row["Score"]: row for row in rows}
    assert by_score["Altman Z''"]["Zone"] == "safe"
    assert by_score["Altman Z (original)"]["Note"] == "missing_components"
    assert by_score["Ohlson O-score"]["Zone"] == "probability 3.60%"
    assert by_score["Ohlson O-score"]["Note"] == "size: in US dollars"
    assert format_scores_table({}) == []
