"""Migration 032 — dividend per share and split ratio of each price bar

Revision ID: 032
Revises: 031
Create Date: 2026-12-22

Yahoo gives the cash dividend per share and the split ratio of a session in the
same answer as its prices, and the ingestion threw them away (issue #96).
``prices_eod`` gains two nullable columns, ``dividend`` and ``split_ratio``:
``NULL`` when the source says nothing, ``0`` when it says there was none.

The columns have **no default** and no row is rewritten: an unknown dividend must
not read as zero, and a backfill would rewrite every compressed chunk.
The stored bars keep ``NULL`` until their series is fetched again in full. The
weekly and monthly aggregates are left alone.

``price_series_adjustments.scheme`` goes from 40 to 80 characters: the scheme that
also names the basis of the dividends does not fit in 40.

The downgrade drops the two columns. It also deletes the recorded schemes longer
than 40 characters: a series without a recorded scheme is fetched again in full,
which is what the former code does with a scheme it does not know.
"""

import sqlalchemy as sa

from alembic import op

revision = "032"
down_revision = "031"

COLUMNS = ("dividend", "split_ratio")

# Policies of ``prices_eod`` and of its aggregates, as created by revision 014.
PRICE_JOBS = """
    SELECT j.job_id
    FROM timescaledb_information.jobs j
    WHERE j.proc_name IN ('policy_compression', 'policy_refresh_continuous_aggregate')
      AND (j.hypertable_name = 'prices_eod'
           OR j.hypertable_name IN (
               SELECT view_name FROM timescaledb_information.continuous_aggregates
               WHERE hypertable_name = 'prices_eod'
               UNION
               SELECT materialization_hypertable_name
               FROM timescaledb_information.continuous_aggregates
               WHERE hypertable_name = 'prices_eod'))
    ORDER BY j.job_id
"""


def _create_price_jobs() -> None:
    op.execute("SELECT add_compression_policy('prices_eod', INTERVAL '14 days')")
    for period, view_name in (("1 week", "prices_weekly"), ("1 month", "prices_monthly")):
        op.execute(f"""
            SELECT add_continuous_aggregate_policy(
                '{view_name}',
                start_offset => NULL,
                end_offset => INTERVAL '{period}',
                schedule_interval => INTERVAL '1 day'
            )
        """)


def upgrade() -> None:
    # The hypertable first, before any of its chunks: a compression or refresh job
    # that is running is waited for while nothing is held.
    op.execute("LOCK TABLE prices_eod IN ACCESS EXCLUSIVE MODE")
    for name in COLUMNS:
        op.add_column("prices_eod", sa.Column(name, sa.Float(), nullable=True))
    op.alter_column(
        "price_series_adjustments",
        "scheme",
        type_=sa.String(80),
        existing_type=sa.String(40),
        existing_nullable=False,
    )


def downgrade() -> None:
    # A downgrade of several revisions is one transaction, and that of 014 deletes
    # the jobs of the prices, which waits for a running one. Holding ``prices_eod``
    # by then, it would wait for a job that waits for it. The jobs are therefore
    # deleted before the table is taken, then created again: no other session sees
    # the new ones before the commit.
    conn = op.get_bind()
    for job_id in conn.execute(sa.text(PRICE_JOBS)).scalars().all():
        conn.execute(sa.text("SELECT delete_job(:job_id)"), {"job_id": job_id})
    op.execute("LOCK TABLE prices_eod IN ACCESS EXCLUSIVE MODE")
    for name in reversed(COLUMNS):
        op.drop_column("prices_eod", name)
    _create_price_jobs()

    op.execute("DELETE FROM price_series_adjustments WHERE length(scheme) > 40")
    op.alter_column(
        "price_series_adjustments",
        "scheme",
        type_=sa.String(40),
        existing_type=sa.String(80),
        existing_nullable=False,
    )
