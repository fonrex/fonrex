"""Migration 035 — the next earnings date of an instrument

Revision ID: 035
Revises: 034
Create Date: 2026-12-27

The calendar of upcoming events (issue #114) needs the next earnings date: the schema held
the ex-dividend date only (``fundamentals_highlights.dividend_ex_date``), and the quarters
already reported (``earnings_history``).

``fundamentals_highlights`` gains four nullable columns with no default:

- ``next_earnings_start`` and ``next_earnings_end``: the day of the next earnings report,
  or the days it is expected between; the same day twice when Yahoo gives one;
- ``next_earnings_estimated``: whether Yahoo estimates the date (``NULL``: it does not say);
- ``event_dates_read_at``: when the event dates were read from Yahoo. ``fetched_at`` moves
  with any update of the row, the solvency ratios included.

No row is rewritten: ``NULL`` means unknown until the next enrichment, and no date is
guessed from the past quarters. The downgrade drops the columns.
"""

import sqlalchemy as sa

from alembic import op

revision = "035"
down_revision = "034"

TABLE = "fundamentals_highlights"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("next_earnings_start", sa.Date(), nullable=True))
    op.add_column(TABLE, sa.Column("next_earnings_end", sa.Date(), nullable=True))
    op.add_column(TABLE, sa.Column("next_earnings_estimated", sa.Boolean(), nullable=True))
    op.add_column(
        TABLE, sa.Column("event_dates_read_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column(TABLE, "event_dates_read_at")
    op.drop_column(TABLE, "next_earnings_estimated")
    op.drop_column(TABLE, "next_earnings_end")
    op.drop_column(TABLE, "next_earnings_start")
