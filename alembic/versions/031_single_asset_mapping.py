"""Migration 031 — at most one mapping of the whole asset per provider

Revision ID: 031
Revises: 030
Create Date: 2026-12-02

A mapping bound to no listing (``asset_listing_id IS NULL``) applies to every
listing of its instrument. The constraint ``uq_asset_listing_provider`` on
``(asset_listing_id, provider_name)`` never refuses two such rows, since PostgreSQL
does not treat two NULL values as equal: two news requests arriving together for an
instrument without a resolved listing could both store the page they found.

This revision keeps one such row per instrument and provider and deletes the others:
a mapping written by hand (``source = 'manual'``) first, then an active one, then the
oldest (lowest ``id``), the row the readers already chose. It then creates the
partial unique index ``uq_asset_mappings_asset_provider`` on ``(asset_id,
provider_name) WHERE asset_listing_id IS NULL``, so that a second one can no longer
be stored.

Running the repair twice changes nothing. The downgrade drops the index and leaves
the data alone: the deleted duplicates are not recorded.
"""

from alembic import op

revision = "031"
down_revision = "030"


def upgrade() -> None:
    op.execute(
        """
        DELETE FROM asset_mappings AS m
        WHERE m.asset_listing_id IS NULL
          AND EXISTS (
              SELECT 1 FROM asset_mappings AS kept
              WHERE kept.asset_id = m.asset_id
                AND kept.provider_name = m.provider_name
                AND kept.asset_listing_id IS NULL
                AND kept.id <> m.id
                AND (
                    (kept.source = 'manual') > (m.source = 'manual')
                    OR ((kept.source = 'manual') = (m.source = 'manual')
                        AND (kept.is_active > m.is_active
                             OR (kept.is_active = m.is_active AND kept.id < m.id)))
                )
          )
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_asset_mappings_asset_provider
        ON asset_mappings (asset_id, provider_name) WHERE asset_listing_id IS NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_asset_mappings_asset_provider")
