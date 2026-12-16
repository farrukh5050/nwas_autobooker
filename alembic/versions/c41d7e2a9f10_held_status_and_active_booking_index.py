"""held status and active booking index

Revision ID: c41d7e2a9f10
Revises: b793342db71d
Create Date: 2026-12-16 17:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'c41d7e2a9f10'
down_revision: Union[str, Sequence[str], None] = 'b793342db71d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Autogenerate does not detect enum values. Needs PostgreSQL 12+ to run inside a transaction.
    op.execute("ALTER TYPE journey_status ADD VALUE IF NOT EXISTS 'held'")
    op.execute("ALTER TYPE event_status ADD VALUE IF NOT EXISTS 'held'")
    op.create_index(
        'uq_bookings_active_group',
        'bookings',
        ['service_date', 'jrny_ids'],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'booked', 'uncertain')"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        'uq_bookings_active_group',
        table_name='bookings',
        postgresql_where=sa.text("status IN ('pending', 'booked', 'uncertain')"),
    )
    # PostgreSQL cannot drop an enum value; 'held' stays in journey_status and event_status, unused.
