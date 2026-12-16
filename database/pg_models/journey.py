from datetime import date, datetime
from enum import Enum

from sqlalchemy import (
    BigInteger,
    String,
    Text,
    Date,
    DateTime,
    UniqueConstraint,
    Index,
    Enum as SAEnum,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from database.postgres import Base


class JourneyStatus(str, Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    HELD = "held"  # needs a human decision; never auto-retried
    BOOKED = "booked"
    SKIPPED = "skipped"
    FAILED = "failed"
    CANCELLED = "cancelled"
    ABORTED = "aborted"


class Journey(Base):
    __tablename__ = "journeys"

    __table_args__ = (
        UniqueConstraint(
            "service_date",
            "cost_center",
            "jrny_id",
            name="uq_journey_service_date",
        ),
        Index(
            "ix_journeys_processing",
            "service_date",
            "status",
        ),
        Index(
            "ix_journeys_run",
            "service_date",
            "cost_center",
            "run",
        ),
    )

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        autoincrement=True,
    )

    jrny_id: Mapped[int] = mapped_column(
        BigInteger,
        index=True,
    )

    service_date: Mapped[date] = mapped_column(Date)

    run: Mapped[str] = mapped_column(String(100))

    cost_center: Mapped[str] = mapped_column(String(50))

    name: Mapped[str] = mapped_column(String(255))

    from_address: Mapped[str] = mapped_column(Text)

    to_address: Mapped[str] = mapped_column(Text)

    from_postcode: Mapped[str | None] = mapped_column(String(10))

    to_postcode: Mapped[str | None] = mapped_column(String(10))

    esc: Mapped[str | None] = mapped_column(String(50))

    mob: Mapped[str | None] = mapped_column(String(20))

    notes: Mapped[str | None] = mapped_column(Text)

    phone_number: Mapped[str | None] = mapped_column(String(50))

    formatted_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True)
    )

    status: Mapped[JourneyStatus] = mapped_column(
        SAEnum(
            JourneyStatus,
            name="journey_status",
            values_callable=lambda enum: [e.value for e in enum],
        ),
        default=JourneyStatus.PENDING,
        server_default=JourneyStatus.PENDING.value,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )