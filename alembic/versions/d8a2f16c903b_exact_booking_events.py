"""Associate replacement work with its original booking and source events.

Revision ID: d8a2f16c903b
Revises: c41d7e2a9f10
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "d8a2f16c903b"
down_revision = "c41d7e2a9f10"
branch_labels = depends_on = None


def upgrade():
    op.add_column("bookings", sa.Column("cost_center", sa.String(50), nullable=False, server_default=""))
    op.add_column("bookings", sa.Column("source_event_ids", postgresql.ARRAY(sa.BigInteger()), nullable=False, server_default="{}"))
    # Backfill only unambiguous memberships. Empty/unknown legacy memberships
    # must be recovered from a backup or reconciled with Autocab before cutover.
    op.execute("""
        UPDATE bookings b SET cost_center = s.cost_center
        FROM (
            SELECT b.id, min(j.cost_center) AS cost_center
            FROM bookings b JOIN journeys j
              ON j.service_date = b.service_date AND j.jrny_id = ANY(b.jrny_ids)
            GROUP BY b.id HAVING count(DISTINCT j.cost_center) = 1
        ) s WHERE b.id = s.id
    """)
    op.drop_index("uq_bookings_active_group", table_name="bookings")
    op.create_index("uq_bookings_active_group", "bookings", ["service_date", "cost_center", "jrny_ids"], unique=True,
                    postgresql_where=sa.text("status IN ('pending', 'booked', 'uncertain')"))
    op.add_column("journey_events", sa.Column("source_key", sa.String(100), nullable=False, server_default=""))
    op.add_column("journey_events", sa.Column("original_booking_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key("fk_event_original_booking", "journey_events", "bookings", ["original_booking_id"], ["id"])
    op.drop_constraint("uq_journey_event", "journey_events", type_="unique")
    op.create_unique_constraint("uq_journey_event", "journey_events",
                                ["service_date", "cost_center", "jrny_id", "event_type", "event_time", "source_key"])
    # Old replacements have no proven cancellation dependency. Require review.
    op.execute("UPDATE journey_events SET status = 'held' WHERE event_type = 'rebook' AND status = 'pending'")


def downgrade():
    # Refuse a lossy downgrade if different revisions now share the old key.
    op.drop_constraint("uq_journey_event", "journey_events", type_="unique")
    op.create_unique_constraint("uq_journey_event", "journey_events",
                                ["service_date", "cost_center", "jrny_id", "event_type", "event_time"])
    op.drop_constraint("fk_event_original_booking", "journey_events", type_="foreignkey")
    op.drop_column("journey_events", "original_booking_id")
    op.drop_column("journey_events", "source_key")
    op.drop_index("uq_bookings_active_group", table_name="bookings")
    op.create_index("uq_bookings_active_group", "bookings", ["service_date", "jrny_ids"], unique=True,
                    postgresql_where=sa.text("status IN ('pending', 'booked', 'uncertain')"))
    op.drop_column("bookings", "source_event_ids")
    op.drop_column("bookings", "cost_center")
