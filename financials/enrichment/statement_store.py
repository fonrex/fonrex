"""The one place where a statement row reaches the database.

Two producers fill ``financial_statements``: the Yahoo enrichment and the
stockanalysis backfill for the quarters Yahoo does not keep. They must not disagree
about what a row is, so the write itself lives here once: the key is the asset, the
statement type, the frequency and the period end. Two writes exist: ``upsert_rows``
replaces what is stored for a period (the Yahoo enrichment asked for that period), and
``insert_rows`` adds only the periods that are absent, leaving every stored row untouched.

The conversion of the figures stays with the producer that read them - each source
publishes a different scale, and a conversion done far from its page is a guess.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Callable

from sqlalchemy import Table
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

if TYPE_CHECKING:
    from database.service import DatabaseService

logger = logging.getLogger(__name__)

#: Columns that identify a row. Everything else is a figure and is written.
KEY_COLUMNS = ("asset_id", "statement_type", "period_type", "period_end")

#: Columns written with every row that say nothing about the figures themselves.
BOOKKEEPING_COLUMNS = ("fetched_at", "currency")


def _insert_that_ignores_a_row_that_exists(
    dialect: str, table: Table
) -> Callable[[dict[str, Any]], Any]:
    """An INSERT that leaves an existing row alone, as the database supports it.

    ``ON CONFLICT DO NOTHING`` makes the database itself the arbiter, so two enrichments
    running at once cannot both decide a period is missing and one overwrite the other.
    Without it the statement is a plain INSERT: the unique constraint refuses the duplicate
    and the caller sees the error - a weaker guarantee, never a silent overwrite.
    """
    key = [table.c[column] for column in KEY_COLUMNS]
    dialect_insert = {"postgresql": postgresql_insert, "sqlite": sqlite_insert}.get(dialect)
    if dialect_insert is None:
        return lambda values: table.insert().values(**values)
    return lambda values: (
        dialect_insert(table).values(**values).on_conflict_do_nothing(index_elements=key)
    )


def insert_rows(db_service: DatabaseService, rows: list[dict[str, Any]]) -> int:
    """Add the rows whose period is not stored yet; return how many were added.

    The caller's own list of known periods may be out of date by the time the rows are
    written - another enrichment may have added the same quarter while the page was in
    flight. The decision therefore belongs to the database, not to a value read before the
    request: a row that already exists is skipped, never updated, so a period keeps the
    source that wrote it first.
    """
    from models import FinancialStatement

    if not rows:
        return 0

    table = FinancialStatement.__table__
    session = db_service.get_session()
    added = 0
    try:
        build = _insert_that_ignores_a_row_that_exists(session.get_bind().dialect.name, table)
        for values in rows:
            result = session.execute(build(values))
            added += max(result.rowcount or 0, 0)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    return added


def upsert_rows(db_service: DatabaseService, rows: list[dict[str, Any]]) -> int:
    """Write the rows, one per (asset, type, frequency, period end); return how many.

    A row whose key exists is updated: the producer asked for this period, so the figures
    it read are the ones that belong there. Two rules keep a refresh from destroying a
    stored figure:

    - Only the figures the producer actually read are in the row. A line the source left
      empty is absent, so it never replaces a stored value with NULL.
    - The short-term investments are the one figure that may be cleared (``None`` in the
      row), because the cash it came with may already hold them. They are not written at
      all when the row carries no cash figure: whether the stored cash already includes
      them depends on the line it came from, which is not stored. With a stored cash they
      stay as they are, with no cash stored they are written as on insert.

    A row left with no figure at all is skipped: nothing is written and nothing counted.
    """
    from models import FinancialStatement

    if not rows:
        return 0

    session = db_service.get_session()
    count = 0
    try:
        for values in rows:
            existing = (
                session.query(FinancialStatement)
                .filter_by(**{column: values[column] for column in KEY_COLUMNS})
                .first()
            )
            write = dict(values)
            figures = {
                column: value
                for column, value in write.items()
                if column not in KEY_COLUMNS and column not in BOOKKEEPING_COLUMNS
            }
            if (
                existing is not None
                and values["statement_type"] == "balance"
                and "cash_and_equivalents" not in figures
                and existing.cash_and_equivalents is not None
            ):
                write.pop("short_term_investments", None)
                figures.pop("short_term_investments", None)
            if not figures:
                continue
            if existing is not None:
                for column, value in write.items():
                    if column not in KEY_COLUMNS:
                        setattr(existing, column, value)
            else:
                session.add(FinancialStatement(**write))
            count += 1
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    return count
