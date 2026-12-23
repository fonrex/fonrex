"""Migration 033 — currency of the analyst estimates

Revision ID: 033
Revises: 032
Create Date: 2026-12-23

Yahoo gives the estimated EPS and the estimated revenue each with its currency, and the
two may differ: TSMC's ADR has its EPS in US dollars and its revenue in Taiwan dollars,
Shell's London line (quoted in pence) its EPS in US dollars. The enrichment threw the
currencies away, and a price cannot be divided by an EPS of unknown currency.

``earnings_trend`` gains two nullable columns, ``eps_currency`` and ``revenue_currency``.
They have no default and no row is rewritten: ``NULL`` means unknown until the next
enrichment of the instrument. The downgrade drops them.
"""

import sqlalchemy as sa

from alembic import op

revision = "033"
down_revision = "032"

COLUMNS = ("eps_currency", "revenue_currency")


def upgrade() -> None:
    for column in COLUMNS:
        op.add_column("earnings_trend", sa.Column(column, sa.String(10), nullable=True))


def downgrade() -> None:
    for column in reversed(COLUMNS):
        op.drop_column("earnings_trend", column)
