"""A Yahoo exchange suffix names a place: ``AIR.PA`` is Airbus in Paris, not any ``AIR``.

A ticker such as ``AIR.PA`` is looked up as it is, then without its suffix when
the catalogue stores the bare symbol (``AIR``) on its listing. The bare symbol
alone is not an identity: ``AIR`` is also AAR Corp in New York, and ``MC`` is
Moelis in New York (listed as ``17M`` in EUR) and LVMH in Paris. The ticker and
the place are therefore checked on the **same** listing: a listing found by the
bare symbol is taken only when that listing itself carries the symbol and is on
the place the suffix names:

* its exchange is one of the codes of that place (MIC ``XPAR``, Google ``EPA``,
  Yahoo ``PAR``, the suffix ``PA``...);
* or its exchange is empty or unknown and it is quoted in a currency of that
  place (EUR for Paris).

Another listing of an instrument whose own ticker is that symbol, a listing on
another known exchange, or a listing in another currency is never taken. A
suffix that names no known place (``BRK.B`` is a share class) gives no lookup
without suffix.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, case, func, literal, or_, select
from sqlalchemy.sql.elements import ColumnElement

from models import Asset, AssetListing, AssetMapping

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Place:
    """An exchange as a Yahoo suffix names it: its codes, currencies and ISIN countries."""

    exchanges: frozenset[str]
    currencies: frozenset[str]
    countries: frozenset[str] = frozenset()


def _place(exchanges: str, currencies: str, countries: str = "") -> Place:
    return Place(
        frozenset(exchanges.split()),
        frozenset(currencies.split()),
        frozenset(countries.split()),
    )


# Yahoo suffix -> codes, currencies and domestic ISIN prefixes of that exchange.
PLACES: dict[str, Place] = {
    "PA": _place("PA XPAR EPA PAR ENXTPA", "EUR", "FR"),
    "AS": _place("AS XAMS AMS ENXTAM", "EUR", "NL"),
    "BR": _place("BR XBRU EBR BRU ENXTBR", "EUR", "BE"),
    "LS": _place("LS XLIS ELI LIS ENXTLS", "EUR", "PT"),
    "IR": _place("IR XDUB ISE", "EUR", "IE"),
    "DE": _place("DE XETR XETRA ETR GER", "EUR", "DE"),
    "F": _place("F XFRA FRA", "EUR", "DE"),
    "MI": _place("MI XMIL BIT MIL", "EUR", "IT"),
    "MC": _place("MC XMAD BME MCE", "EUR", "ES"),
    "HE": _place("HE XHEL HEL", "EUR", "FI"),
    "VI": _place("VI XWBO VIE", "EUR", "AT"),
    "L": _place("L XLON LON LSE", "GBP GBX", "GB JE GG IM"),
    "SW": _place("SW XSWX SWX EBS", "CHF", "CH LI"),
    "ST": _place("ST XSTO STO", "SEK", "SE"),
    "CO": _place("CO XCSE CPH", "DKK", "DK FO GL"),
    "OL": _place("OL XOSL OSL", "NOK", "NO"),
    "TO": _place("TO XTSE TSE TOR", "CAD", "CA"),
    "T": _place("T XTKS TYO JPX", "JPY", "JP"),
    "HK": _place("HK XHKG HKG", "HKD", "HK"),
    "AX": _place("AX XASX ASX", "AUD", "AU"),
}

# Exchanges without a Yahoo suffix: a listing there is never on a suffixed place.
_OTHER_EXCHANGES = frozenset(
    "XNYS XNAS XASE ARCX NYSE NASDAQ NYQ NMS NGM NCM AMEX ARCA BATS PCX OTC".split()
)
KNOWN_EXCHANGES = frozenset().union(*(place.exchanges for place in PLACES.values())) | (
    _OTHER_EXCHANGES
)


@dataclass(frozen=True)
class TickerLookup:
    """A symbol to look up, and the place its listing must be on (``None``: any)."""

    symbol: str
    place: Place | None = None


def ticker_lookups(ticker: str) -> list[TickerLookup]:
    """The ticker as it is, then its bare symbol on the place its suffix names."""
    normalized = ticker.strip().upper()
    lookups = [TickerLookup(normalized)]
    symbol, dot, suffix = normalized.rpartition(".")
    place = PLACES.get(suffix) if dot else None
    if symbol and place is not None:
        lookups.append(TickerLookup(symbol, place))
    return lookups


def listing_on(place: Place) -> ColumnElement[bool]:
    """SQL condition: the listing (``asset_listings``) is on that place."""
    exchange = func.upper(func.coalesce(AssetListing.exchange, ""))
    return or_(
        exchange.in_(sorted(place.exchanges)),
        and_(
            exchange.not_in(sorted(KNOWN_EXCHANGES)),
            func.upper(AssetListing.currency).in_(sorted(place.currencies)),
        ),
    )


def listing_named(symbol: str, place: Place) -> ColumnElement[bool]:
    """SQL condition: the listing itself carries ``symbol`` on ``place``."""
    return and_(AssetListing.ticker == symbol, listing_on(place))


def verified_symbol_rank(requested_ticker: str) -> ColumnElement[int]:
    """0 when the listing has a verified YahooFinance symbol equal to ``requested_ticker``."""
    normalized = requested_ticker.strip().upper()
    has_verified = (
        select(1)
        .where(
            AssetMapping.asset_listing_id == AssetListing.id,
            AssetMapping.provider_name == "YahooFinance",
            AssetMapping.is_active.is_(True),
            func.upper(func.trim(AssetMapping.provider_ticker)) == normalized,
            AssetMapping.source != "csv_import",
            or_(
                AssetMapping.source == "manual",
                AssetMapping.last_verified_at.is_not(None),
            ),
        )
        .correlate(AssetListing)
        .exists()
    )
    return case((has_verified, 0), else_=1)


def place_country_rank(place: Place | None) -> ColumnElement[int]:
    """0 when ``Asset.isin`` starts with a country of ``place``, else 1 (tie-break only)."""
    if place is None or not place.countries:
        return literal(1)
    country = func.upper(func.substr(func.trim(func.coalesce(Asset.isin, "")), 1, 2))
    return case((country.in_(sorted(place.countries)), 0), else_=1)


def place_exchange_rank(place: Place) -> ColumnElement[int]:
    """0 when the exchange of the listing is recorded as ``place``, 1 when it is unknown."""
    exchange = func.upper(func.coalesce(AssetListing.exchange, ""))
    return case((exchange.in_(sorted(place.exchanges)), 0), else_=1)


def homonym_ranks(requested_ticker: str, place: Place) -> tuple[ColumnElement[int], ...]:
    """What separates two companies carrying the bare symbol on ``place``.

    An active listing comes first: a reader that accepts inactive listings then
    names the same company as the readers that do not. Two companies with equal
    ranks are ambiguous (:func:`warn_homonym_tie`).
    """
    return (
        case((AssetListing.is_active.is_(True), 0), else_=1),
        verified_symbol_rank(requested_ticker),
        place_exchange_rank(place),
        place_country_rank(place),
    )


def homonym_order(requested_ticker: str, place: Place) -> tuple[ColumnElement[Any], ...]:
    """Deterministic SQL order between listings carrying the bare symbol on ``place``."""
    return (
        *homonym_ranks(requested_ticker, place),
        AssetListing.is_primary.desc(),
        AssetListing.id.asc(),
    )


def listing_homonym_tiebreak(requested_ticker: str, place: Place, listing: Any) -> tuple[int, ...]:
    """In-memory twin of :func:`homonym_ranks` on a loaded listing."""
    normalized = requested_ticker.strip().upper()
    verified = any(
        getattr(mapping, "provider_name", None) == "YahooFinance"
        and bool(getattr(mapping, "is_active", False))
        and (getattr(mapping, "provider_ticker", "") or "").strip().upper() == normalized
        and getattr(mapping, "source", None) != "csv_import"
        and (
            getattr(mapping, "source", None) == "manual"
            or getattr(mapping, "last_verified_at", None) is not None
        )
        for mapping in (getattr(listing, "mappings", None) or [])
    )
    asset = getattr(listing, "asset", None)
    isin = (getattr(asset, "isin", "") or "").strip().upper()
    in_country = bool(place.countries and len(isin) >= 2 and isin[:2] in place.countries)
    on_exchange = (getattr(listing, "exchange", "") or "").upper() in place.exchanges
    active = bool(getattr(listing, "is_active", False))
    return tuple(0 if first else 1 for first in (active, verified, on_exchange, in_country))


def warn_homonym_tie(
    requested_ticker: str, chosen_isin: str | None, other_isin: str | None
) -> None:
    """Warn when nothing in :func:`homonym_ranks` separates two companies."""
    logger.warning(
        "Ambiguous ticker %s matches multiple instruments (%s, %s); choosing %s",
        requested_ticker.strip().upper(),
        chosen_isin or "unknown ISIN",
        other_isin or "unknown ISIN",
        chosen_isin or "unknown ISIN",
    )
