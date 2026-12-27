"""Keep a stored price series on one adjustment basis.

Yahoo adjusts a whole history again after each split (``close``, ``open``,
``high``, ``low``) and each dividend (``adj_close``): the prices of past sessions
change. A series is fetched in one piece, then completed bar by bar. If the new
bars were simply added after a split or a dividend, they would be adjusted on
another basis than the stored ones, and a false return would appear where they
meet — about minus the dividend yield, or -75 % after a four-for-one split.

So an ingestion that completes a series also fetches its last stored bars
(:data:`OVERLAP_SESSIONS`) and compares them with the source
(:func:`adjustment_changed`). When they differ, the whole series is fetched again
and replaces the stored one.

A dividend or a split changes the prices of the sessions before it only. Published
late, once the compared bars all come after it, it would go unseen: the overlap is
longer than a quarter, and the dividends and splits are compared with the prices.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Awaitable, Callable, Iterable, Optional

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from concurrency import run_sync
from database.price_series import session_date
from models import PriceEOD, PriceSeriesAdjustment

ADJUSTMENT_SCHEME = "close:splits;adj_close:splits+dividends;dividend:splits"
"""How the bars written today are adjusted: ``close`` is the traded close
(adjusted for splits only), ``adj_close`` also accounts for dividends, and
``dividend`` is per share on the basis of ``close``. A series recorded with another
scheme (its bars hold no dividend) is fetched again in full."""

# Stored bars fetched again next to the new ones, to compare them with the source: a
# little more than a quarter, so that a dividend or a split published late is found.
OVERLAP_SESSIONS = 70

# Stored bars compared with a source that gives no adjusted close (TradingView). It has
# no late dividend to tell, and its closes may differ slightly from Yahoo's: comparing
# more of them would only make it refused more often next to a Yahoo history.
UNADJUSTED_OVERLAP_SESSIONS = 5

# Relative difference above which a stored price no longer matches the source.
# Prices are kept to eight significant digits: an unchanged price differs by far
# less, the smallest dividends by far more.
ADJUSTMENT_TOLERANCE = 1e-4


def _day(value: date | datetime) -> date:
    return session_date(value)


def _differs(stored: float | None, fetched: float | None) -> bool:
    if stored is None or fetched is None:
        return False
    if stored == fetched:
        return False
    scale = max(abs(stored), abs(fetched))
    return scale > 0 and abs(stored - fetched) / scale > ADJUSTMENT_TOLERANCE


def adjustment_changed(stored: Iterable[dict[str, Any]], fetched: Iterable[dict[str, Any]]) -> bool:
    """Whether the source now gives other figures for sessions already stored.

    ``stored`` and ``fetched`` are bars with ``time``, ``close``, ``adj_close``,
    ``dividend`` and ``split_ratio``. Sessions present on one side only are not
    compared, nor a dividend or a split unknown (``None``) on one side.

    TradingView gives no ``adj_close``. A stored bar without one while the source
    now gives one counts as a change: the series is then fetched again in full,
    so that its dividend-adjusted prices are all known on one basis again.
    """
    fetched_by_day = {_day(bar["time"]): bar for bar in fetched}
    for bar in stored:
        fresh = fetched_by_day.get(_day(bar["time"]))
        if fresh is None:
            continue
        if any(
            _differs(bar.get(name), fresh.get(name))
            for name in ("close", "dividend", "split_ratio")
        ):
            return True
        stored_adjusted, fetched_adjusted = bar.get("adj_close"), fresh.get("adj_close")
        if stored_adjusted is None and fetched_adjusted is not None:
            return True
        if _differs(stored_adjusted, fetched_adjusted):
            return True
    return False


@dataclass(frozen=True)
class StoredSeries:
    """First and last stored sessions, bar count and recorded scheme of a series, and
    whether any of its bars has a price adjusted for dividends."""

    first: Optional[date]
    last: Optional[date]
    count: int
    scheme: Optional[str]
    adjusted: bool = False


def stored_series(session: Session, listing_id: int, resolution: str) -> StoredSeries:
    first, last, count, adjusted = session.execute(
        select(
            func.min(PriceEOD.timestamp),
            func.max(PriceEOD.timestamp),
            func.count(),
            func.count(PriceEOD.adj_close),
        ).where(PriceEOD.asset_listing_id == listing_id, PriceEOD.resolution == resolution)
    ).one()
    scheme = session.execute(
        select(PriceSeriesAdjustment.scheme).where(
            PriceSeriesAdjustment.asset_listing_id == listing_id,
            PriceSeriesAdjustment.resolution == resolution,
        )
    ).scalar()
    return StoredSeries(
        first=session_date(first) if first else None,
        last=session_date(last) if last else None,
        count=count or 0,
        scheme=scheme,
        adjusted=bool(adjusted),
    )


async def awaits_dividends(
    get_session: Callable[[], Session], listing_id: int, resolution: str, source: str
) -> bool:
    """Whether a daily series must be fetched again for its dividends, new session or not.

    Its bars follow another scheme than :data:`ADJUSTMENT_SCHEME`: they hold no dividend.
    TradingView gives none, so it is not asked for them.
    """
    if resolution != "1D" or source == "tradingview":
        return False
    stored = await run_sync(_in_session, get_session, stored_series, listing_id, resolution)
    return stored.count > 0 and stored.scheme != ADJUSTMENT_SCHEME


def edge_bars(
    session: Session, listing_id: int, resolution: str, newest: bool, limit: int
) -> list[dict[str, Any]]:
    """The ``limit`` newest (or oldest) stored bars of a series, oldest first."""
    order = PriceEOD.timestamp.desc() if newest else PriceEOD.timestamp.asc()
    rows = session.execute(
        select(
            PriceEOD.timestamp.label("time"),
            PriceEOD.close,
            PriceEOD.adj_close,
            PriceEOD.dividend,
            PriceEOD.split_ratio,
        )
        .where(PriceEOD.asset_listing_id == listing_id, PriceEOD.resolution == resolution)
        .order_by(order)
        .limit(limit)
    ).all()
    return sorted((dict(row._mapping) for row in rows), key=lambda bar: _day(bar["time"]))


def _unadjusted(bars: list[dict[str, Any]]) -> bool:
    """Whether the source gives no price adjusted for dividends (TradingView)."""
    return all(bar["adj_close"] is None for bar in bars)


def _comparable(
    edge: list[dict[str, Any]], fetched: list[dict[str, Any]], newest: bool
) -> list[dict[str, Any]]:
    """The bars of ``edge`` to compare with ``fetched``: those nearest to the new
    sessions only when the source gives no adjusted close."""
    if not _unadjusted(fetched):
        return edge
    if newest:
        return edge[-UNADJUSTED_OVERLAP_SESSIONS:]
    return edge[:UNADJUSTED_OVERLAP_SESSIONS]


@dataclass
class SeriesFetch:
    """What :func:`fetch_on_one_basis` fetched, and whether it is the whole series."""

    result: Optional[dict[str, Any]] = None
    bars: list[dict[str, Any]] | None = None
    rebase_reason: Optional[str] = None
    whole_series: bool = False
    error: Optional[str] = None

    @property
    def note(self) -> Optional[str]:
        """The note of the source, and why the whole series was fetched again."""
        notes = [
            (self.result or {}).get("note"),
            self.rebase_reason and f"Whole history fetched again: {self.rebase_reason}",
        ]
        return "; ".join(note for note in notes if note) or None


def _not_replaced(result: dict[str, Any], compared: bool = True) -> SeriesFetch:
    """The refusal of a source without adjusted close to replace adjusted prices, with
    the note of the answer (why Yahoo was not the source)."""
    source = result.get("source_used") or "the source"
    why = (
        f"The stored history does not match {source}, which gives no "
        "dividend-adjusted price to replace it"
        if compared
        else f"The stored history has dividend-adjusted prices and {source} gives none "
        "to replace them"
    )
    note = result.get("note")
    return SeriesFetch(error=f"{why}: nothing was written" + (f" ({note})" if note else ""))


def _no_usable_price(result: dict[str, Any]) -> SeriesFetch:
    """The refusal of an answer whose bars all lack a price (``normalize_bars``)."""
    source = result.get("source_used") or "the source"
    return SeriesFetch(error=f"No usable price in the answer of {source}: nothing was written")


Fetch = Callable[[date, date], Awaitable[Optional[dict[str, Any]]]]


async def fetch_on_one_basis(
    fetch: Fetch,
    normalize: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
    get_session: Callable[[], Session],
    listing_id: int,
    resolution: str,
    start: date,
    end: date,
    force_refresh: bool,
    source: str = "auto",
) -> SeriesFetch:
    """Fetch the bars of ``start``..``end`` so that the series stays on one basis.

    - Nothing stored: the window is fetched; it is the whole series.
    - Forced refresh, or a series stored with another scheme or none: the
      stored range and the window are fetched again in one piece.
    - Otherwise the window is fetched with the stored bars next to it
      (:data:`OVERLAP_SESSIONS`). If the source gives other figures for them, the
      stored range and the window are fetched again in one piece; if not, only
      the bars outside the stored range are kept.
    - A source that gives no adjusted close (TradingView, Yahoo being unavailable) never
      replaces a series that has adjusted prices: nothing is written, and the next
      ingestion compares or fetches the series again. Each request may fall back on its
      own, so the bars of the full fetch are the ones checked. Only a forced refresh that
      names TradingView as its ``source`` replaces them: a choice, not a fallback.
    - A series of an earlier scheme is right but for its dividends: such a source
      completes it as above, and the next ingestion asks for the whole series again. A
      series without a scheme is not completed: its ``close`` is adjusted for dividends.

    A series fetched in one piece is to replace the stored range (``whole_series``).
    """
    stored = await run_sync(_in_session, get_session, stored_series, listing_id, resolution)
    reason: Optional[str] = None
    edge: list[dict[str, Any]] = []
    # The last stored session itself is asked again when the series is up to date but
    # awaits its dividends: the sessions to add still come after it.
    forward = stored.count > 0 and start >= stored.last
    if stored.count:
        if force_refresh:
            reason = "forced refresh"
        elif stored.scheme != ADJUSTMENT_SCHEME:
            reason = (
                "stored before the adjustment scheme was recorded"
                if stored.scheme is None
                else "stored with an earlier adjustment scheme"
            )
        else:
            edge = await run_sync(
                _in_session,
                get_session,
                edge_bars,
                listing_id,
                resolution,
                forward,
                OVERLAP_SESSIONS + 1 if forward else OVERLAP_SESSIONS,
            )
            if edge and forward:
                start = min(start, _day(edge[0]["time"]))
                # The bar before the compared ones is fetched, not compared: the first
                # bar of an answer lacks what a session without a price just before it
                # carries to it (``normalize_bars``), and would look changed.
                edge = edge[-OVERLAP_SESSIONS:]
            elif edge:
                end = max(end, _day(edge[-1]["time"]))
    if reason:
        start, end = min(start, stored.first), max(end, stored.last)

    result = await fetch(start, end)
    if not result or not result.get("bars"):
        return SeriesFetch(error=result.get("error") if result else "No data fetched")
    bars = normalize(result["bars"])
    if not bars:
        return _no_usable_price(result)

    protected = stored.adjusted and not (force_refresh and source == "tradingview")
    if reason and protected and _unadjusted(bars):
        if force_refresh or stored.scheme is None:
            return _not_replaced(result, compared=False)
        reason = None
        edge = await run_sync(
            _in_session,
            get_session,
            edge_bars,
            listing_id,
            resolution,
            forward,
            UNADJUSTED_OVERLAP_SESSIONS,
        )
        if adjustment_changed(edge, bars):
            return _not_replaced(result)
        # They match: the comparison below finds no change, only the new sessions are kept.

    if edge and adjustment_changed(_comparable(edge, bars, forward), bars):
        # A split or a dividend the stored series does not know: the source has
        # adjusted the stored sessions again. The new bars alone would not match them.
        reason = "the source adjusted the stored bars again (split or dividend)"
        result = await fetch(min(start, stored.first), max(end, stored.last))
        if not result or not result.get("bars"):
            why = result.get("error") if result else None
            return SeriesFetch(
                error="The stored history no longer matches the source (split or dividend) "
                "and could not be fetched again: nothing was written" + (f" ({why})" if why else "")
            )
        bars = normalize(result["bars"])
        if not bars:
            return _no_usable_price(result)
        if protected and _unadjusted(bars):
            return _not_replaced(result)
    elif edge:
        # The stored bars still match: only the new sessions are written.
        if forward:
            bars = [bar for bar in bars if _day(bar["time"]) > stored.last]
        else:
            bars = [bar for bar in bars if _day(bar["time"]) < stored.first]

    return SeriesFetch(
        result=result,
        bars=bars,
        rebase_reason=reason,
        whole_series=reason is not None or not stored.count,
    )


async def record_scheme(
    get_session: Callable[[], Session], listing_id: int, resolution: str
) -> None:
    """Record that the whole series has just been written with :data:`ADJUSTMENT_SCHEME`."""
    await run_sync(
        _in_session, get_session, record_series_scheme, listing_id, resolution, commit=True
    )


def _in_session(get_session: Callable[[], Session], work, *args, commit: bool = False):
    """Run ``work(session, *args)`` in a session of its own."""
    session = get_session()
    try:
        result = work(session, *args)
        if commit:
            session.commit()
        return result
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def record_series_scheme(session: Session, listing_id: int, resolution: str) -> None:
    """Record that the stored series follows :data:`ADJUSTMENT_SCHEME`. The caller commits."""
    table = PriceSeriesAdjustment.__table__
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    now = datetime.now(UTC)
    statement = insert(table).values(
        asset_listing_id=listing_id, resolution=resolution, scheme=ADJUSTMENT_SCHEME, fetched_at=now
    )
    session.execute(
        statement.on_conflict_do_update(
            index_elements=["asset_listing_id", "resolution"],
            set_={"scheme": ADJUSTMENT_SCHEME, "fetched_at": now},
        )
    )
