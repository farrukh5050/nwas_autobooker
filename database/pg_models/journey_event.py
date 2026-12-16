from datetime import date, datetime
from datetime import date, datetime

from sqlalchemy import BigInteger, Date, DateTime, Index, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from database.postgres import Base
from .enums import EventStatus, EventType, pg_enum

class JourneyEvent(Base):
    __tablename__ = "journey_events"
    __table_args__ = (
        UniqueConstraint(
            "service_date", "cost_center", "jrny_id", "event_type", "event_time",
            name="uq_journey_event",
        ),
        Index("ix_journey_events_pending", "service_date", "status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    service_date: Mapped[date] = mapped_column(Date)
    cost_center: Mapped[str] = mapped_column(String(50))
    jrny_id: Mapped[int] = mapped_column(BigInteger)
    event_type: Mapped[EventType] = mapped_column(pg_enum(EventType, "event_type"))
    # New time for time_change/rebook; the journey's own time for cancelled/aborted (as the old code stored it).
    event_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[EventStatus] = mapped_column(
        pg_enum(EventStatus, "event_status"),
        default=EventStatus.PENDING,
        server_default=EventStatus.PENDING.value,
    )
    # Rebooks keep their journey snapshot here (name, addresses, phone...).
    payload: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )