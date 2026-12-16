from datetime import date, datetime

from sqlalchemy import BigInteger, Date, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from database.postgres import Base
from .enums import BookingStatus, pg_enum

class Booking(Base):
    __tablename__ = "bookings"
    __table_args__ = (
        Index("ix_bookings_service_status", "service_date", "status"),
        # One live booking per exact journey set per day; the database refuses a second claim.
        Index(
            "uq_bookings_active_group",
            "service_date",
            "cost_center",
            "jrny_ids",
            unique=True,
            postgresql_where=text("status IN ('pending', 'booked', 'uncertain')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    service_date: Mapped[date] = mapped_column(Date)
    cost_center: Mapped[str] = mapped_column(String(50), default="", server_default="")
    source_event_ids: Mapped[list[int]] = mapped_column(ARRAY(BigInteger), default=list, server_default="{}")
    autocab_booking_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    # Journey ids covered by this booking, stored sorted (exact-set match = plain equality).
    jrny_ids: Mapped[list[int]] = mapped_column(ARRAY(BigInteger), server_default="{}")
    status: Mapped[BookingStatus] = mapped_column(
        pg_enum(BookingStatus, "booking_status"),
        default=BookingStatus.PENDING,
        server_default=BookingStatus.PENDING.value,
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(String(100))  # reason code only, never response bodies
    replaces_id: Mapped[int | None] = mapped_column(ForeignKey("bookings.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

