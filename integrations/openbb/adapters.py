"""OpenBB Workspace response adapters and formatters.

Transforms Fonrex domain responses into contracts expected by OpenBB Workspace widgets:
- type: "metric"  -> list of {"label": str, "value": Any, "delta": Optional[Any]}
- type: "chart"   -> Plotly Figure JSON {"data": [...], "layout": {...}}
- type: "table"   -> AgGrid row array [ { ... }, ... ]
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional


def _to_plain_value(val: Any) -> Any:
    """Convert Decimal, datetime, and date to JSON-friendly primitives."""
    if isinstance(val, Decimal):
        return int(val) if val % 1 == 0 else float(val)
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    return val


def _to_dict(obj: Any) -> Dict[str, Any]:
    """Coerce Pydantic models or dict-like objects to a standard dictionary."""
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump") and callable(getattr(obj, "model_dump")):
        res = obj.model_dump(mode="python")
        if isinstance(res, dict):
            return res
    if hasattr(obj, "dict") and callable(getattr(obj, "dict")):
        res = obj.dict()
        if isinstance(res, dict):
            return res
    return {}


# ──────────────────────────────────────────────────────────────────────────────
# Metric Adapters (type: "metric")
# ──────────────────────────────────────────────────────────────────────────────


def _to_num(val: Any) -> Any:
    val = _to_plain_value(val)
    if isinstance(val, (int, float)):
        return val
    if isinstance(val, str):
        try:
            f = float(val)
            return int(f) if f.is_integer() else f
        except (ValueError, TypeError):
            pass
    return val


def format_quote_metric(quote_obj: Any) -> List[Dict[str, Any]]:
    """Format quote snapshot into OpenBB metric cards."""
    data = _to_dict(quote_obj)
    ticker = data.get("ticker", "N/A")
    price = _to_num(data.get("price") or data.get("close"))
    change = _to_num(data.get("change"))
    change_pct = _to_num(data.get("change_pct"))
    volume = _to_plain_value(data.get("volume"))
    high = _to_num(data.get("high"))
    low = _to_num(data.get("low"))
    prev_close = _to_num(data.get("previous_close"))

    if isinstance(price, (int, float)):
        price = round(price, 2)
    if isinstance(change, (int, float)):
        change = round(change, 2)
    if isinstance(change_pct, (int, float)):
        change_pct = round(change_pct, 2)
    if isinstance(high, (int, float)):
        high = round(high, 2)
    if isinstance(low, (int, float)):
        low = round(low, 2)
    if isinstance(prev_close, (int, float)):
        prev_close = round(prev_close, 2)

    metrics: List[Dict[str, Any]] = [
        {
            "label": f"{ticker} Price",
            "value": price,
            "delta": change_pct,
        }
    ]

    if change is not None or change_pct is not None:
        metrics.append(
            {
                "label": "Change",
                "value": f"{change:+.2f}" if isinstance(change, (int, float)) else change,
                "delta": f"{change_pct:+.2f}%"
                if isinstance(change_pct, (int, float))
                else change_pct,
            }
        )

    if prev_close is not None:
        metrics.append({"label": "Previous Close", "value": prev_close, "delta": None})
    if high is not None:
        metrics.append({"label": "Day High", "value": high, "delta": None})
    if low is not None:
        metrics.append({"label": "Day Low", "value": low, "delta": None})
    if volume is not None:
        metrics.append({"label": "Volume", "value": volume, "delta": None})

    return metrics


def _percent(ratio: Any) -> str:
    """A ratio shown as a percentage with two decimals: 0.0412 -> '4.12%'."""
    return f"{Decimal(str(ratio)) * 100:.2f}%"


# Short names of the tiles, by series.
MACRO_TILE_NAMES = {
    "DGS10": "US 10Y Treasury",
    # The same rate read from the Treasury yield curve, when FRED gives none.
    "treasury:nominal:10Y": "US 10Y Treasury",
    "YC.B.U2.EUR.4F.G_N_A.SV_C_YM.SR_10Y": "Euro AAA 10Y",
    "FM.D.U2.EUR.4F.KR.DFR.LEV": "ECB deposit rate",
    "CISS.D.U2.Z0Z.4F.EC.SS_CIN.IDX": "Euro stress index (CISS)",
}


def _macro_tile(rate: Dict[str, Any]) -> Dict[str, Any]:
    value = rate.get("value")
    if value is None:
        shown = "N/A"
    elif rate.get("unit") == "index":
        shown = f"{Decimal(str(value)):.4f}"
    else:
        # A rate is a ratio (0.0412): it is shown as a percentage (4.12%).
        shown = _percent(value)
    label = MACRO_TILE_NAMES.get(rate.get("series_id") or "") or rate.get("label") or "Rate"
    details = [str(rate["observation_date"])] if rate.get("observation_date") else []
    if rate.get("freshness") == "stale":
        details.append("stale")
    if details:
        label = f"{label} ({', '.join(details)})"
    return {"label": label, "value": shown, "delta": None}


def format_macro_rates_metric(macro_obj: Any) -> List[Dict[str, Any]]:
    """Format macro rates (FRED, ECB) into OpenBB metric cards, one per series."""
    data = _to_dict(macro_obj)
    rates = [_to_dict(rate) for rate in data.get("rates") or []]
    if not rates and data.get("risk_free_rate"):
        rates = [_to_dict(data["risk_free_rate"])]
    if not rates:
        return [{"label": "US 10Y Treasury", "value": "N/A", "delta": None}]
    return [_macro_tile(rate) for rate in rates]


FACTOR_LABELS = {
    "MKT_RF": "Market (MKT-RF)",
    "SMB": "Size (SMB)",
    "HML": "Value (HML)",
    "RMW": "Profitability (RMW)",
    "CMA": "Investment (CMA)",
    "MOM": "Momentum (MOM)",
}


def _rounded(value: Any, digits: int = 4) -> Any:
    value = _to_num(value)
    return round(value, digits) if isinstance(value, (int, float)) else value


def _percent_or_none(ratio: Any) -> Optional[str]:
    ratio = _to_num(ratio)
    return _percent(ratio) if isinstance(ratio, (int, float)) else None


def format_risk_table(risk_obj: Any) -> List[Dict[str, Any]]:
    """Risk of a listing (``GET /risk/{ticker}``) as AgGrid rows: the metric, its value
    (returns, losses and rates as percentages, the ratios as numbers) and what it rests on.
    A figure that cannot be measured is empty, with the reason in the detail."""
    data = _to_dict(risk_obj)
    rates = _to_dict(data.get("risk_free_rate"))
    drawdown = _to_dict(data.get("max_drawdown"))
    confidence = _to_num(data.get("confidence"))
    level = f"{confidence:.1%}" if isinstance(confidence, (int, float)) else "?"
    no_rate = rates.get("reason") or "no risk-free rate"
    has_rate = rates.get("mean") is not None

    def row(metric: str, value: Any, detail: Any = None) -> Dict[str, Any]:
        return {"Metric": metric, "Value": value, "Detail": detail}

    def ratio_detail(key: str, undefined: str) -> Optional[str]:
        """Why a ratio is empty: no rate, or, with a rate, a zero denominator."""
        if data.get(key) is not None:
            return None
        return undefined if has_rate else no_rate

    if has_rate:
        source = rates.get("source") or ""
        span = f"{rates.get('first_observation')} → {rates.get('last_observation')}"
        rate_detail = f"{source}, {span}" if source else span
    else:
        rate_detail = no_rate
    rows: List[Dict[str, Any]] = [
        row(
            "Period",
            f"{data.get('start')} → {data.get('end')}",
            f"{data.get('returns')} daily returns over {data.get('years')} years",
        ),
        row("Annualised return", _percent_or_none(data.get("annualized_return")), "Geometric"),
        row(
            "Annualised volatility",
            _percent_or_none(data.get("annualized_volatility")),
            "Daily returns × √252",
        ),
        row(
            "Maximum drawdown",
            _percent_or_none(drawdown.get("value")),
            (
                f"Peak {drawdown.get('peak')}, trough {drawdown.get('trough')}, "
                + (
                    f"recovered {drawdown['recovery']}"
                    if drawdown.get("recovery")
                    else "not recovered"
                )
            )
            if drawdown
            else None,
        ),
        row("Calmar ratio", _rounded(data.get("calmar_ratio"), 2), "Return / maximum drawdown"),
        row(
            f"Historical VaR ({level})",
            _percent_or_none(data.get("historical_var")),
            "Daily return quantile",
        ),
        row(
            f"Historical CVaR ({level})",
            _percent_or_none(data.get("historical_cvar")),
            "Mean daily return beyond the VaR",
        ),
        row(f"Gaussian VaR ({level})", _percent_or_none(data.get("gaussian_var")), None),
        row(f"Gaussian CVaR ({level})", _percent_or_none(data.get("gaussian_cvar")), None),
        row(
            "Sharpe ratio",
            _rounded(data.get("sharpe_ratio"), 2),
            ratio_detail("sharpe_ratio", "Not defined: the excess returns never vary"),
        ),
        row(
            "Sortino ratio",
            _rounded(data.get("sortino_ratio"), 2),
            ratio_detail("sortino_ratio", "Not defined: no return below the risk-free rate"),
        ),
        row(
            f"Risk-free rate ({rates.get('currency') or '?'}, mean)",
            _percent_or_none(rates.get("mean")),
            rate_detail,
        ),
    ]
    rows += [row("Warning", warning) for warning in data.get("warnings") or []]
    return rows


def format_factor_exposure_table(exposure_obj: Any) -> List[Dict[str, Any]]:
    """Factor exposure of a listing as AgGrid rows: alpha, one row per beta, then the fit."""
    data = _to_dict(exposure_obj)
    alpha = _to_dict(data.get("alpha"))
    per_year = 252 if data.get("frequency") == "daily" else 12
    alpha_error = _to_num(alpha.get("std_error"))
    rows: List[Dict[str, Any]] = [
        {
            "Coefficient": "Alpha (annualised)",
            "Value": _rounded(alpha.get("annualized")),
            "Std error": _rounded(alpha_error * per_year)
            if isinstance(alpha_error, (int, float))
            else None,
            "t-stat": _rounded(alpha.get("t_stat"), 2),
        }
    ]
    for name, beta in (data.get("betas") or {}).items():
        beta = _to_dict(beta)
        rows.append(
            {
                "Coefficient": FACTOR_LABELS.get(name, name),
                "Value": _rounded(beta.get("value")),
                "Std error": _rounded(beta.get("std_error")),
                "t-stat": _rounded(beta.get("t_stat"), 2),
            }
        )
    for label, key in (
        ("R²", "r_squared"),
        ("Adjusted R²", "adj_r_squared"),
        ("Residual volatility (annualised)", "residual_volatility"),
    ):
        rows.append(
            {
                "Coefficient": label,
                "Value": _rounded(data.get(key)),
                "Std error": None,
                "t-stat": None,
            }
        )
    rows.append(
        {
            "Coefficient": f"Periods ({data.get('frequency')}, {data.get('start')} → {data.get('end')})",
            "Value": data.get("periods"),
            "Std error": None,
            "t-stat": None,
        }
    )
    if data.get("converted_from"):
        rows.append(
            {
                "Coefficient": "Prices converted to USD from",
                "Value": data["converted_from"],
                "Std error": None,
                "t-stat": None,
            }
        )
    rows += [
        {"Coefficient": "Warning", "Value": warning, "Std error": None, "t-stat": None}
        for warning in data.get("warnings") or []
    ]
    return rows


# ──────────────────────────────────────────────────────────────────────────────
# Chart Adapters (type: "chart" -> Plotly Figure JSON)
# ──────────────────────────────────────────────────────────────────────────────


def _normalize_date_str(val: Any) -> Any:
    val = _to_plain_value(val)
    if isinstance(val, str) and len(val) == 10 and val[2] == "-" and val[5] == "-":
        m, d, y = val.split("-")
        return f"{y}-{m}-{d}"
    return val


def format_candlestick_chart(
    ticker: str,
    records: List[Dict[str, Any]],
    title: Optional[str] = None,
) -> Dict[str, Any]:
    """Format OHLCV records into a standard Plotly candlestick figure dictionary."""
    dates: List[str] = []
    opens: List[Optional[float]] = []
    highs: List[Optional[float]] = []
    lows: List[Optional[float]] = []
    closes: List[Optional[float]] = []
    volumes: List[Optional[int]] = []

    for r in records:
        d = r.get("Date") or r.get("time") or r.get("timestamp")
        dates.append(_normalize_date_str(d))
        opens.append(_to_plain_value(r.get("Open") or r.get("open")))
        highs.append(_to_plain_value(r.get("High") or r.get("high")))
        lows.append(_to_plain_value(r.get("Low") or r.get("low")))
        closes.append(_to_plain_value(r.get("Close") or r.get("close")))
        volumes.append(_to_plain_value(r.get("Volume") or r.get("volume")))

    data_traces: List[Dict[str, Any]] = [
        {
            "type": "candlestick",
            "name": ticker,
            "x": dates,
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
        }
    ]

    layout: Dict[str, Any] = {
        "title": title or f"{ticker} OHLCV",
        "xaxis": {
            "rangeslider": {"visible": False},
            "type": "date",
        },
        "yaxis": {
            "title": "Price",
        },
        "margin": {"l": 50, "r": 20, "t": 40, "b": 40},
    }

    return {
        "data": data_traces,
        "layout": layout,
    }


def format_indicator_chart(
    ticker: str,
    indicator_name: str,
    series_list: List[Any],
) -> Dict[str, Any]:
    """Format indicator series into a Plotly line figure dictionary."""
    data_traces: List[Dict[str, Any]] = []

    for s in series_list:
        s_dict = _to_dict(s)
        name = s_dict.get("name", indicator_name)
        values = s_dict.get("values", [])
        xs = []
        ys = []
        for pt in values:
            pt_dict = _to_dict(pt)
            t = pt_dict.get("t")
            v = pt_dict.get("v")
            if v is not None:
                xs.append(_to_plain_value(t))
                ys.append(_to_plain_value(v))

        data_traces.append(
            {
                "type": "scatter",
                "mode": "lines",
                "name": name,
                "x": xs,
                "y": ys,
            }
        )

    return {
        "data": data_traces,
        "layout": {
            "title": f"{ticker} {indicator_name.upper()}",
            "xaxis": {"rangeslider": {"visible": False}},
            "yaxis": {"title": indicator_name.upper()},
            "margin": {"l": 50, "r": 20, "t": 40, "b": 40},
        },
    }


def format_technical_multi_chart(
    ticker: str,
    indicators_result: Any,
) -> Dict[str, Any]:
    """Format multi-indicator results into a multi-trace Plotly line chart."""
    result_dict = _to_dict(indicators_result)
    indicators = result_dict.get("indicators", {})

    data_traces: List[Dict[str, Any]] = []

    for ind_name, ind_res in indicators.items():
        ind_dict = _to_dict(ind_res)
        series_list = ind_dict.get("series", [])
        for s in series_list:
            s_dict = _to_dict(s)
            s_name = s_dict.get("name", ind_name)
            values = s_dict.get("values", [])
            xs = []
            ys = []
            for pt in values:
                pt_dict = _to_dict(pt)
                v = pt_dict.get("v")
                t = pt_dict.get("t")
                if v is not None:
                    xs.append(_to_plain_value(t))
                    ys.append(_to_plain_value(v))
            data_traces.append(
                {
                    "type": "scatter",
                    "mode": "lines",
                    "name": s_name,
                    "x": xs,
                    "y": ys,
                }
            )

    return {
        "data": data_traces,
        "layout": {
            "title": f"{ticker} Technical Indicators",
            "xaxis": {"rangeslider": {"visible": False}},
            "yaxis": {"title": "Value"},
            "margin": {"l": 50, "r": 20, "t": 40, "b": 40},
        },
    }


def format_technical_chart_overlay(
    ticker: str,
    chart_payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Format candlesticks with indicator overlays into a Plotly figure."""
    timestamps = chart_payload.get("timestamps", [])
    ohlcv = chart_payload.get("ohlcv", {})
    indicators = chart_payload.get("indicators", {})

    data_traces: List[Dict[str, Any]] = [
        {
            "type": "candlestick",
            "name": ticker,
            "x": timestamps,
            "open": ohlcv.get("open", []),
            "high": ohlcv.get("high", []),
            "low": ohlcv.get("low", []),
            "close": ohlcv.get("close", []),
        }
    ]

    for ind_name, values in indicators.items():
        data_traces.append(
            {
                "type": "scatter",
                "mode": "lines",
                "name": ind_name,
                "x": timestamps,
                "y": values,
            }
        )

    return {
        "data": data_traces,
        "layout": {
            "title": f"{ticker} Technical Chart",
            "xaxis": {"rangeslider": {"visible": False}},
            "yaxis": {"title": "Price"},
            "margin": {"l": 50, "r": 20, "t": 40, "b": 40},
        },
    }


# ──────────────────────────────────────────────────────────────────────────────
# Table Adapters (type: "table" -> list[dict])
# ──────────────────────────────────────────────────────────────────────────────


def format_fundamentals_table(eodhd_data: Any) -> List[Dict[str, Any]]:
    """Flatten nested EODHD fundamentals data into AgGrid table rows."""
    data = _to_dict(eodhd_data)
    rows: List[Dict[str, Any]] = []

    priority_sections = [
        "Highlights",
        "Valuation",
        "General",
        "SharesStats",
        "Technicals",
        "SplitsDividends",
        "AnalystRatings",
        "ESGScores",
    ]

    for section in priority_sections:
        section_data = data.get(section)
        if isinstance(section_data, dict):
            for key, val in section_data.items():
                if isinstance(val, dict):
                    for sub_key, sub_val in val.items():
                        if not isinstance(sub_val, (dict, list)):
                            rows.append(
                                {
                                    "category": section,
                                    "metric": f"{key} - {sub_key}",
                                    "value": _to_plain_value(sub_val),
                                }
                            )
                elif not isinstance(val, list):
                    rows.append(
                        {
                            "category": section,
                            "metric": key,
                            "value": _to_plain_value(val),
                        }
                    )

    # If no priority section matched, flatten top level
    if not rows:
        for k, v in data.items():
            if not isinstance(v, (dict, list)):
                rows.append({"category": "Overview", "metric": k, "value": _to_plain_value(v)})

    return rows


def format_fundamentals_deep_table(deep_data: Any) -> List[Dict[str, Any]]:
    """Flatten deep fundamentals sections into table rows."""
    data = _to_dict(deep_data)
    rows: List[Dict[str, Any]] = []

    def _flatten_item(sec_name: str, item: Any):
        if isinstance(item, dict):
            for k, v in item.items():
                if isinstance(v, dict):
                    for sub_k, sub_v in v.items():
                        if not isinstance(sub_v, (dict, list)):
                            rows.append(
                                {
                                    "section": f"{sec_name}.{k}",
                                    "field": sub_k,
                                    "value": _to_plain_value(sub_v),
                                }
                            )
                elif isinstance(v, list):
                    for idx, list_elem in enumerate(v[:20]):
                        if isinstance(list_elem, dict):
                            for sub_k, sub_v in list_elem.items():
                                if not isinstance(sub_v, (dict, list)):
                                    rows.append(
                                        {
                                            "section": f"{sec_name}.{k} [{idx + 1}]",
                                            "field": sub_k,
                                            "value": _to_plain_value(sub_v),
                                        }
                                    )
                        elif not isinstance(list_elem, (dict, list)):
                            rows.append(
                                {
                                    "section": f"{sec_name}.{k}",
                                    "field": f"item_{idx + 1}",
                                    "value": _to_plain_value(list_elem),
                                }
                            )
                else:
                    rows.append({"section": sec_name, "field": k, "value": _to_plain_value(v)})
        elif isinstance(item, list):
            for idx, elem in enumerate(item[:20]):
                if isinstance(elem, dict):
                    for k, v in elem.items():
                        if not isinstance(v, (dict, list)):
                            rows.append(
                                {
                                    "section": f"{sec_name} [{idx + 1}]",
                                    "field": k,
                                    "value": _to_plain_value(v),
                                }
                            )
                elif not isinstance(elem, (dict, list)):
                    rows.append(
                        {
                            "section": sec_name,
                            "field": f"item_{idx + 1}",
                            "value": _to_plain_value(elem),
                        }
                    )

    for section, content in data.items():
        if section in {"meta", "error", "message"}:
            continue
        _flatten_item(section, content)

    return rows


def format_dcf_table(dcf_data: Any) -> List[Dict[str, Any]]:
    """Flatten DCF valuation outputs into table rows."""
    data = _to_dict(dcf_data)
    ticker = data.get("ticker", "N/A")
    currency = data.get("currency", "USD")
    current_price = _to_plain_value(data.get("current_price"))

    rows: List[Dict[str, Any]] = [
        {"category": "Summary", "metric": "Ticker", "value": ticker},
        {"category": "Summary", "metric": "Currency", "value": currency},
        {"category": "Summary", "metric": "Current Price", "value": current_price},
    ]

    consensus = _to_plain_value(data.get("consensus_value"))
    consensus_upside = _to_plain_value(data.get("consensus_upside_pct"))
    if consensus is not None:
        rows.append({"category": "Summary", "metric": "Consensus Fair Value", "value": consensus})
    if consensus_upside is not None:
        rows.append(
            {
                "category": "Summary",
                "metric": "Consensus Upside (%)",
                "value": f"{consensus_upside:+.2f}%"
                if isinstance(consensus_upside, (int, float))
                else consensus_upside,
            }
        )

    # Models breakdown
    models = data.get("models", {})
    for m_key, m_val in models.items():
        m_dict = _to_dict(m_val)
        m_name = m_dict.get("model_name", m_key.upper())
        val_per_share = _to_plain_value(m_dict.get("intrinsic_value_per_share"))
        upside = _to_plain_value(m_dict.get("upside_pct"))
        term_val = _to_plain_value(m_dict.get("terminal_value"))

        rows.append(
            {"category": "Models", "metric": f"{m_name} — Intrinsic Value", "value": val_per_share}
        )
        if upside is not None:
            rows.append(
                {
                    "category": "Models",
                    "metric": f"{m_name} — Upside (%)",
                    "value": f"{upside:+.2f}%" if isinstance(upside, (int, float)) else upside,
                }
            )
        if term_val is not None:
            rows.append(
                {"category": "Models", "metric": f"{m_name} — Terminal Value", "value": term_val}
            )

    # WACC breakdown
    wacc_data = data.get("wacc") or {}
    if wacc_data:
        w_dict = _to_dict(wacc_data)
        for w_key in ["wacc", "cost_of_equity", "cost_of_debt", "beta_used", "tax_rate"]:
            if w_key in w_dict:
                v = _to_plain_value(w_dict[w_key])
                if w_key != "beta_used" and v is not None:
                    try:
                        v_str = f"{float(v) * 100:.2f}%"
                    except (ValueError, TypeError):
                        v_str = str(v)
                else:
                    v_str = str(v)
                rows.append(
                    {"category": "WACC", "metric": w_key.replace("_", " ").title(), "value": v_str}
                )

    return rows


def format_dcf_compare_table(dcf_data: Any) -> List[Dict[str, Any]]:
    """Format DCF model comparisons side-by-side into table rows."""
    data = _to_dict(dcf_data)
    models = data.get("models", {})
    currency = data.get("currency", "USD")
    current_price = _to_plain_value(data.get("current_price"))

    rows: List[Dict[str, Any]] = []
    for m_key, m_val in models.items():
        m_dict = _to_dict(m_val)
        intrinsic = _to_plain_value(m_dict.get("intrinsic_value_per_share"))
        upside = _to_plain_value(m_dict.get("upside_pct"))
        try:
            up_float = round(float(upside), 2) if upside is not None else None
        except (ValueError, TypeError):
            up_float = upside
        try:
            iv_float = round(float(intrinsic), 2) if intrinsic is not None else None
        except (ValueError, TypeError):
            iv_float = intrinsic
        rows.append(
            {
                "model_key": m_key,
                "model_name": m_dict.get("model_name", m_key),
                "current_price": current_price,
                "intrinsic_value": iv_float,
                "upside_pct": up_float,
                "currency": currency,
            }
        )
    return rows


def format_dcf_sensitivity_table(sensitivity_data: Any) -> List[Dict[str, Any]]:
    """Flatten DCF sensitivity matrix into a list of row cells."""
    data = _to_dict(sensitivity_data)
    matrix = data.get("matrix", [])
    model = data.get("model", "fcf")

    rows: List[Dict[str, Any]] = []
    for row in matrix:
        for cell in row:
            c_dict = _to_dict(cell)
            w = _to_plain_value(c_dict.get("wacc"))
            g = _to_plain_value(c_dict.get("terminal_growth"))
            iv = _to_plain_value(c_dict.get("intrinsic_value"))
            up = _to_plain_value(c_dict.get("upside_pct"))

            try:
                w_str = f"{float(w) * 100:.1f}%"
            except (ValueError, TypeError):
                w_str = str(w)

            try:
                g_str = f"{float(g) * 100:.1f}%"
            except (ValueError, TypeError):
                g_str = str(g)

            try:
                iv_float = round(float(iv), 2) if iv is not None else None
            except (ValueError, TypeError):
                iv_float = iv

            try:
                up_float = round(float(up), 2) if up is not None else None
            except (ValueError, TypeError):
                up_float = up

            rows.append(
                {
                    "model": model,
                    "wacc": w_str,
                    "terminal_growth": g_str,
                    "intrinsic_value": iv_float,
                    "upside_pct": up_float,
                }
            )
    return rows


def format_batch_quotes_table(quotes_dict: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Convert batch quotes dictionary into AgGrid rows."""
    rows: List[Dict[str, Any]] = []
    for ticker, payload in quotes_dict.items():
        if not payload or not isinstance(payload, dict):
            rows.append(
                {
                    "ticker": ticker,
                    "price": None,
                    "change": None,
                    "change_pct": None,
                    "volume": None,
                    "is_realtime": False,
                    "source": "unavailable",
                }
            )
            continue

        qdata = payload.get("data") or {}
        price = _to_plain_value(qdata.get("close") or qdata.get("price"))
        change = _to_plain_value(qdata.get("change"))
        change_pct = _to_plain_value(qdata.get("change_pct"))
        volume = _to_plain_value(qdata.get("volume"))

        rows.append(
            {
                "ticker": ticker,
                "price": price,
                "change": change,
                "change_pct": change_pct,
                "volume": volume,
                "is_realtime": payload.get("is_realtime", False),
                "source": payload.get("source", "unknown"),
            }
        )
    return rows


def format_etf_details_table(etf_data: Any) -> List[Dict[str, Any]]:
    """Format ETF details into table rows."""
    data = _to_dict(etf_data)
    fields = [
        ("isin", "ISIN"),
        ("name", "Name"),
        ("ticker", "Ticker"),
        ("net_expense_ratio", "TER (Total Expense Ratio)"),
        ("total_net_assets", "AUM (Total Net Assets)"),
        ("domicile", "Domicile"),
        ("replication_method", "Replication Method"),
        ("distribution_policy", "Distribution Policy"),
        ("index_tracked", "Index Tracked"),
        ("inception_date", "Inception Date"),
        ("nb_holdings", "Number of Holdings"),
    ]

    rows: List[Dict[str, Any]] = []
    for field_key, label in fields:
        val = data.get(field_key)
        if val is not None:
            rows.append({"metric": label, "value": _to_plain_value(val)})

    return rows


def format_factor_returns_chart(series_obj: Any) -> Dict[str, Any]:
    """Cumulative returns of the factors of a dataset (RF left out) as a Plotly figure."""
    data = _to_dict(series_obj)
    rows = data.get("data") or []
    factors = [name for name in data.get("factors") or [] if name != "RF"]
    traces = []
    for name in factors:
        growth, xs, ys = 1.0, [], []
        for row in rows:
            value = row.get(name)
            if value is None:
                continue
            growth *= 1 + float(value)
            xs.append(_to_plain_value(row.get("date")))
            ys.append(round(growth - 1, 6))
        traces.append(
            {
                "type": "scatter",
                "mode": "lines",
                "name": FACTOR_LABELS.get(name, name),
                "x": xs,
                "y": ys,
            }
        )
    return {
        "data": traces,
        "layout": {
            "title": f"{data.get('label', data.get('dataset'))} — cumulative returns (USD)",
            "xaxis": {"rangeslider": {"visible": False}},
            "yaxis": {"title": "Cumulative return", "tickformat": ".0%"},
            "margin": {"l": 50, "r": 20, "t": 40, "b": 40},
        },
    }


# Short names of the Eurostat indicators, for the tiles and the charts.
INDICATOR_NAMES = {
    "hicp": "Inflation (HICP)",
    "hicp_core": "Core inflation",
    "unemployment": "Unemployment",
    "gdp_qoq": "GDP q/q",
    "gdp_yoy": "GDP y/y",
    "economic_sentiment": "Economic sentiment",
    "consumer_confidence": "Consumer confidence",
}


def _period_label(period: Any, frequency: Optional[str]) -> str:
    """``2026-09-01`` -> ``Sep 2026``; a quarter -> ``2026-Q2``."""
    day = period if isinstance(period, date) else date.fromisoformat(str(period))
    if frequency == "quarterly":
        return f"{day.year}-Q{(day.month - 1) // 3 + 1}"
    return day.strftime("%b %Y")


def _indicator_tile(item: Dict[str, Any]) -> Dict[str, Any]:
    name = INDICATOR_NAMES.get(item.get("indicator") or "") or item.get("label") or "Indicator"
    load = _to_dict(item.get("load") or {})
    value = item.get("value")
    details = []
    if item.get("period"):
        details.append(_period_label(item["period"], item.get("frequency")))
    if item.get("status") == "e":
        details.append("estimate")
    if load.get("status") == "failed":
        details.append("not refreshed")
    label = f"{name} ({', '.join(details)})" if details else name
    if value is None:
        return {"label": label, "value": "N/A", "delta": None}
    change = item.get("change")
    if item.get("unit") == "ratio":
        # A ratio (0.038) is shown as a percentage (3.80%), its change in points.
        shown = _percent(value)
        delta = None if change is None else round(float(change) * 100, 2)
    else:
        shown = f"{float(value):.1f}"
        delta = None if change is None else round(float(change), 1)
    return {"label": label, "value": shown, "delta": delta}


def format_macro_indicators_metric(indicators_obj: Any) -> List[Dict[str, Any]]:
    """Latest Eurostat indicators of a country as OpenBB metric cards, one per indicator.

    ``delta`` is the change on the previous period: in percentage points for a
    rate, in points for an index or a balance.
    """
    data = _to_dict(indicators_obj)
    items = [_to_dict(item) for item in data.get("indicators") or []]
    if not items:
        return [{"label": "Eurostat indicators", "value": "N/A", "delta": None}]
    return [_indicator_tile(item) for item in items]


def format_macro_indicator_chart(series_obj: Any) -> Dict[str, Any]:
    """One Eurostat indicator over time as a Plotly figure, one line per country."""
    data = _to_dict(series_obj)
    is_rate = data.get("unit") == "ratio"
    traces = []
    for series in data.get("series") or []:
        series = _to_dict(series)
        observations = [_to_dict(o) for o in series.get("observations") or []]
        traces.append(
            {
                "type": "scatter",
                "mode": "lines",
                "name": series.get("geo"),
                "x": [_to_plain_value(o.get("period")) for o in observations],
                "y": [o.get("value") for o in observations],
            }
        )
    name = INDICATOR_NAMES.get(data.get("indicator") or "") or data.get("label") or "Indicator"
    return {
        "data": traces,
        "layout": {
            "title": f"{name} — Eurostat",
            "xaxis": {"rangeslider": {"visible": False}},
            "yaxis": {
                "title": "Rate"
                if is_rate
                else ("Index" if data.get("unit") == "index" else "Balance"),
                "tickformat": ".1%" if is_rate else ".1f",
            },
            "margin": {"l": 50, "r": 20, "t": 40, "b": 40},
        },
    }


# Names of the figures checked against the SEC, as shown in the table.
SEC_FIGURE_NAMES = {
    "revenue": "Revenue",
    "gross_profit": "Gross profit",
    "operating_income": "Operating income",
    "net_income": "Net income",
    "eps_basic": "EPS (basic)",
    "eps_diluted": "EPS (diluted)",
    "shares_basic": "Shares (basic)",
    "shares_diluted": "Shares (diluted)",
    "interest_expense": "Interest expense",
    "tax_provision": "Income tax",
    "total_assets": "Total assets",
    "total_liabilities": "Total liabilities",
    "operating_cashflow": "Operating cash flow",
    "investing_cashflow": "Investing cash flow",
    "financing_cashflow": "Financing cash flow",
    "capex": "Capex",
    "dividends_paid": "Dividends paid",
}
SEC_STATUS_LABELS = {
    "mismatch": "Mismatch",
    "missing_yahoo": "Missing at Yahoo",
    "missing_sec": "Not filed with the SEC",
    "match": "Match",
}
# Order of the rows of a year: what needs a look first.
_SEC_STATUS_ORDER = {"mismatch": 0, "missing_yahoo": 1, "missing_sec": 2, "match": 3}


ESEF_STATUS_LABELS = {
    "mismatch": "Mismatch",
    "missing_yahoo": "Missing at Yahoo",
    "missing_esef": "Not in the ESEF filing",
    "match": "Match",
}
_ESEF_STATUS_ORDER = {"mismatch": 0, "missing_yahoo": 1, "missing_esef": 2, "match": 3}


def _note_row(year: Optional[str], note: str, source: str) -> Dict[str, Any]:
    columns = (source, "Yahoo", "Gap", "Concept", "Filing")
    return {"Year": year, "Figure": "—", "Status": note, **dict.fromkeys(columns)}


def _check_rows(
    check_obj: Any,
    *,
    source: str,
    value_key: str,
    link_key: str,
    labels: Dict[str, str],
    order: Dict[str, int],
    nothing: str,
) -> List[Dict[str, Any]]:
    """A check of the Yahoo statements against filed ones, as AgGrid rows: one row per
    fiscal year and figure, the gaps first; ``Gap`` is (Yahoo - filed) / filed, in percent."""
    data = _to_dict(check_obj)
    rows: List[Dict[str, Any]] = []
    for year in data.get("years") or []:
        year = _to_dict(year)
        label = str(year.get("period_end"))
        if year.get("note"):
            rows.append(_note_row(label, year["note"], source))
            continue
        for warning in year.get("warnings") or []:
            rows.append(_note_row(label, warning, source))
        figures = sorted(
            (_to_dict(figure) for figure in year.get("figures") or []),
            key=lambda figure: order.get(figure.get("status"), 9),
        )
        for figure in figures:
            difference = figure.get("difference")
            rows.append(
                {
                    "Year": label,
                    "Figure": SEC_FIGURE_NAMES.get(figure.get("column"), figure.get("column")),
                    "Status": labels.get(figure.get("status"), figure.get("status")),
                    source: _to_plain_value(figure.get(value_key)),
                    "Yahoo": _to_plain_value(figure.get("yahoo")),
                    "Gap": None if difference is None else f"{float(difference) * 100:+.2f}%",
                    "Concept": figure.get("concept"),
                    "Filing": figure.get(link_key),
                }
            )
    if not rows:
        rows.append(_note_row(None, nothing, source))
    return rows


def format_sec_check_table(check_obj: Any) -> List[Dict[str, Any]]:
    """The check of the Yahoo statements against the SEC filings as AgGrid rows.

    One row per fiscal year and figure, the gaps first. ``Gap`` is (Yahoo - SEC) / SEC,
    in percent; ``Filing`` links to the filing on EDGAR.
    """
    return _check_rows(
        check_obj,
        source="SEC",
        value_key="sec",
        link_key="filing_url",
        labels=SEC_STATUS_LABELS,
        order=_SEC_STATUS_ORDER,
        nothing="No fiscal year filed with the SEC",
    )


def format_esef_check_table(check_obj: Any) -> List[Dict[str, Any]]:
    """The check of the Yahoo statements against the ESEF filings as AgGrid rows.

    One row per fiscal year and figure, the gaps first. ``Gap`` is (Yahoo - ESEF) / ESEF,
    in percent; ``Filing`` opens the filing in the viewer of filings.xbrl.org.
    """
    return _check_rows(
        check_obj,
        source="ESEF",
        value_key="esef",
        link_key="viewer_url",
        labels=ESEF_STATUS_LABELS,
        order=_ESEF_STATUS_ORDER,
        nothing="No fiscal year filed in ESEF",
    )


_OFFSET_NAME = re.compile(r"^\d{1,3}[DWMY]$")


def format_treasury_curve_chart(curve_obj: Any) -> Dict[str, Any]:
    """The Treasury yield curve of a day as a Plotly figure, one line per day compared.

    The maturities are categories, shortest first, so that the short end of the
    curve stays readable; each comparison is a dotted line named after its date.
    """
    data = _to_dict(curve_obj)
    curve_day = _to_plain_value(data.get("date"))
    lines = [(f"{curve_day}", data.get("points") or [], "solid")]
    for comparison in data.get("comparisons") or []:
        comparison = _to_dict(comparison)
        if comparison.get("date"):
            found = str(_to_plain_value(comparison["date"]))
            requested = str(comparison.get("requested") or "").strip().upper()
            # An offset (1M, 1Y) is named with the day found; a date is its own name.
            name = f"{requested} before ({found})" if _OFFSET_NAME.match(requested) else found
            lines.append((name, comparison.get("points") or [], "dot"))
    tenors = [_to_dict(point).get("tenor") for point in data.get("points") or []]
    for _, points, _ in lines[1:]:
        tenors += [
            _to_dict(p).get("tenor") for p in points if _to_dict(p).get("tenor") not in tenors
        ]
    traces = []
    for name, points, dash in lines:
        values = {_to_dict(p).get("tenor"): _to_dict(p).get("value") for p in points}
        traces.append(
            {
                "type": "scatter",
                "mode": "lines+markers",
                "name": name,
                "x": tenors,
                "y": [values.get(tenor) for tenor in tenors],
                "line": {"dash": dash},
            }
        )
    kind = "real yields (TIPS)" if data.get("curve") == "real" else "par yields"
    return {
        "data": traces,
        "layout": {
            "title": f"US Treasury curve, {kind} — {curve_day}",
            "xaxis": {"title": "Maturity", "type": "category"},
            "yaxis": {"title": "Yield", "tickformat": ".2%"},
            "margin": {"l": 50, "r": 20, "t": 40, "b": 40},
        },
    }


def format_treasury_series_chart(series_obj: Any) -> Dict[str, Any]:
    """Treasury maturities or spreads over time as a Plotly figure, one line each.

    A spread (``10Y-2Y``) gets a zero line: below it, the curve is inverted.
    """
    data = _to_dict(series_obj)
    traces, names = [], []
    for series in data.get("series") or []:
        series = _to_dict(series)
        observations = [_to_dict(o) for o in series.get("observations") or []]
        names.append(series.get("tenor") or "")
        traces.append(
            {
                "type": "scatter",
                "mode": "lines",
                "name": series.get("tenor"),
                "x": [_to_plain_value(o.get("date")) for o in observations],
                "y": [o.get("value") for o in observations],
            }
        )
    layout: Dict[str, Any] = {
        "title": f"US Treasury {', '.join(names)}",
        "xaxis": {"rangeslider": {"visible": False}},
        "yaxis": {
            "title": "Yield" if not any("-" in n for n in names) else "Spread",
            "tickformat": ".2%",
        },
        "margin": {"l": 50, "r": 20, "t": 40, "b": 40},
    }
    if any("-" in name for name in names):
        layout["shapes"] = [
            {
                "type": "line",
                "xref": "paper",
                "x0": 0,
                "x1": 1,
                "yref": "y",
                "y0": 0,
                "y1": 0,
                "line": {"dash": "dash", "width": 1},
            }
        ]
    return {"data": traces, "layout": layout}


COT_REPORT_LABELS = {
    "legacy": "Legacy",
    "tff": "Traders in Financial Futures",
    "disaggregated": "Disaggregated",
}


def format_cot_signals_chart(signals_obj: Any) -> Dict[str, Any]:
    """The positioning of one type of trader in one market as a Plotly figure.

    The net position (contracts, left axis, with a zero line) and the COT index
    (0 to 100, right axis, dotted) report by report; the index starts once the
    market has reports over the whole window.
    """
    data = _to_dict(signals_obj)
    signals = [_to_dict(signal) for signal in data.get("signals") or []]
    days = [_to_plain_value(signal.get("date")) for signal in signals]
    category = _to_dict(data.get("category"))
    window = data.get("window_weeks")
    report = COT_REPORT_LABELS.get(data.get("report"), data.get("report"))
    return {
        "data": [
            {
                "type": "scatter",
                "mode": "lines",
                "name": f"Net position, {category.get('label', '')}",
                "x": days,
                "y": [signal.get("net") for signal in signals],
                "fill": "tozeroy",
            },
            {
                "type": "scatter",
                "mode": "lines",
                "name": f"COT index ({window} weeks)",
                "x": days,
                "y": [signal.get("cot_index") for signal in signals],
                "yaxis": "y2",
                "line": {"dash": "dot"},
            },
        ],
        "layout": {
            "title": f"{data.get('name')} — {category.get('label')} (CFTC, {report})",
            "xaxis": {"rangeslider": {"visible": False}},
            "yaxis": {"title": "Net position (contracts)", "zeroline": True},
            "yaxis2": {
                "title": "COT index",
                "overlaying": "y",
                "side": "right",
                "range": [0, 100],
                "showgrid": False,
            },
            "legend": {"orientation": "h"},
            "margin": {"l": 60, "r": 50, "t": 40, "b": 40},
        },
    }


def _cot_reading(index: Optional[float]) -> str:
    """Where the net position stands in its window, not its sign: a net short position
    can be at the top of its window (less short than ever), and the reverse."""
    if index is None:
        return ""
    if index >= 90:
        return "Top of window"
    if index <= 10:
        return "Bottom of window"
    return ""


def format_cot_extremes_table(extremes_obj: Any) -> List[Dict[str, Any]]:
    """The latest report of several markets as AgGrid rows, the most extreme first."""
    data = _to_dict(extremes_obj)
    rows: List[Dict[str, Any]] = []
    for item in data.get("markets") or []:
        item = _to_dict(item)
        signal = _to_dict(item.get("signal"))
        share = signal.get("net_share")
        index = signal.get("cot_index")
        rows.append(
            {
                "Market": item.get("name"),
                "Code": item.get("market"),
                "Report date": _to_plain_value(signal.get("date")),
                "Published": _to_plain_value(signal.get("published_on")),
                "Net": signal.get("net"),
                "Net % OI": None if share is None else round(share * 100, 2),
                "Change": signal.get("change"),
                "COT index": index,
                "Reading": _cot_reading(index),
            }
        )
    for code in data.get("missing") or []:
        rows.append({"Market": "No report stored", "Code": code})
    return rows


# ──────────────────────────────────────────────────────────────────────────────
# Ratios and scores by fiscal year (type: "table")
# ──────────────────────────────────────────────────────────────────────────────

RATIO_FAMILIES = ("profitability", "liquidity", "efficiency", "solvency", "valuation")
SCORES = (
    ("piotroski", "Piotroski F-score"),
    ("altman_z_double_prime", "Altman Z''"),
    ("altman_z_original", "Altman Z (original)"),
    ("beneish", "Beneish M-score"),
    ("ohlson", "Ohlson O-score"),
)


def _shown(measure: Dict[str, Any]) -> Any:
    """A figure as the table shows it: ratios as percentages, days to one decimal, the
    others rounded; empty when it cannot be measured."""
    value = _to_num(measure.get("value"))
    if not isinstance(value, (int, float)):
        return None
    unit = measure.get("unit")
    if unit == "ratio":
        return _percent(value)
    if unit == "days":
        return round(value, 1)
    if unit == "amount":
        return round(value)
    return round(value, 4)


def _note(measure: Dict[str, Any]) -> Optional[str]:
    """Why a figure is empty, or what to know about it (derived lines, two sources)."""
    if measure.get("value") is None:
        missing = measure.get("missing") or []
        reason = measure.get("reason") or "not measured"
        return f"{reason}: {', '.join(missing)}" if missing else reason
    notes = list(measure.get("warnings") or [])
    if measure.get("derived_inputs"):
        notes.append("derived: " + ", ".join(measure["derived_inputs"]))
    if measure.get("mixed_sources"):
        notes.append("sources: " + ", ".join(measure.get("sources") or []))
    return "; ".join(notes) or None


def format_ratios_table(ratios_obj: Any) -> List[Dict[str, Any]]:
    """Ratios of a listing (``GET /ratios/{ticker}``) as AgGrid rows: one row per ratio,
    one column per fiscal year (most recent first, the estimated ones before, marked
    "(est.)"), and the note of the latest published year, then of the estimated ones."""
    data = _to_dict(ratios_obj)
    years = [_to_dict(year) for year in data.get("years") or []]
    rows: List[Dict[str, Any]] = []
    if not years:
        return rows
    estimates = [_to_dict(year) for year in data.get("estimates") or []]
    for family in RATIO_FAMILIES:
        for key, latest in (years[0].get(family) or {}).items():
            row: Dict[str, Any] = {"Family": family.capitalize(), "Ratio": key}
            for year in estimates:
                measure = (year.get(family) or {}).get(key) or {}
                row[f"{_to_plain_value(year.get('period_end'))} (est.)"] = _shown(measure)
            for year in years:
                measure = (year.get(family) or {}).get(key) or {}
                row[str(_to_plain_value(year.get("period_end")))] = _shown(measure)
            estimated = [(year.get(family) or {}).get(key) for year in estimates]
            notes = dict.fromkeys(_note(measure) for measure in estimated if measure)
            row["Note"] = (
                "; ".join(
                    note
                    for note in (_note(latest), *(f"est.: {text}" for text in notes if text))
                    if note
                )
                or None
            )
            rows.append(row)
    return rows


def format_scores_table(scores_obj: Any) -> List[Dict[str, Any]]:
    """Scores of a listing (``GET /scores/{ticker}``) as AgGrid rows: each score, then its
    components, one column per fiscal year, with the zone and the note of the latest year."""
    data = _to_dict(scores_obj)
    years = [_to_dict(year) for year in data.get("years") or []]
    rows: List[Dict[str, Any]] = []
    if not years:
        return rows
    for key, label in SCORES:
        latest = years[0].get(key) or {}
        row: Dict[str, Any] = {"Score": label}
        for year in years:
            score = year.get(key) or {}
            value = _to_num(score.get("value"))
            row[str(_to_plain_value(year.get("period_end")))] = (
                round(value, 4) if isinstance(value, (int, float)) else None
            )
        probability = _to_num(latest.get("probability"))
        zone = latest.get("zone")
        if isinstance(probability, (int, float)):
            zone = f"probability {_percent(probability)}"
        row["Zone"] = zone
        row["Note"] = latest.get("reason") or "; ".join(latest.get("notes") or []) or None
        rows.append(row)
        for component in latest.get("components") or {}:
            line: Dict[str, Any] = {"Score": f"  · {component}"}
            for year in years:
                measure = ((year.get(key) or {}).get("components") or {}).get(component) or {}
                value = _to_num(measure.get("value"))
                line[str(_to_plain_value(year.get("period_end")))] = (
                    round(value, 4) if isinstance(value, (int, float)) else None
                )
            line["Zone"] = None
            line["Note"] = _note((latest.get("components") or {}).get(component) or {})
            rows.append(line)
    return rows
