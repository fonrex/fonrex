"""Migration 034 — the day a listing started on its exchange

Revision ID: 034
Revises: 033
Create Date: 2026-12-26

A company may trade over the counter before it joins the NYSE or the Nasdaq, and Yahoo
gives both periods as one series: measured on 18 such companies, 17 had bars of before
that listing (issue #108). Nothing in the schema told them apart.

``asset_listings`` gains two nullable columns: ``listed_since``, the first session on the
exchange, and ``listed_since_source``, who gave it (``manual``: set by hand). ``NULL``
means unknown, never "since the first bar", and no row is rewritten: the date is not
guessed from the prices. A check keeps the two columns together, so that a date always
says where it comes from. No bar is touched. The downgrade drops the columns, and the
dates set by hand with them.
"""

import sqlalchemy as sa

from alembic import op

revision = "034"
down_revision = "033"

CHECK = "ck_asset_listings_listed_since_source"


def upgrade() -> None:
    op.add_column("asset_listings", sa.Column("listed_since", sa.Date(), nullable=True))
    op.add_column("asset_listings", sa.Column("listed_since_source", sa.String(50), nullable=True))
    op.create_check_constraint(
        CHECK, "asset_listings", "(listed_since IS NULL) = (listed_since_source IS NULL)"
    )


def downgrade() -> None:
    op.drop_constraint(CHECK, "asset_listings", type_="check")
    op.drop_column("asset_listings", "listed_since_source")
    op.drop_column("asset_listings", "listed_since")
