from datetime import date

from sqlalchemy import Date, Float, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from database.postgres import Base


class AddressCache(Base):
    __tablename__ = "address_cache"

    query: Mapped[str] = mapped_column(Text, primary_key=True)
    text: Mapped[str | None] = mapped_column(Text)
    lat: Mapped[float | None] = mapped_column(Float)
    lng: Mapped[float | None] = mapped_column(Float)
    zone_id: Mapped[int | None] = mapped_column(Integer)
    zone_name: Mapped[str | None] = mapped_column(String(255))
    post_code: Mapped[str | None] = mapped_column(String(20))
    town: Mapped[str | None] = mapped_column(String(100))
    last_used: Mapped[date] = mapped_column(Date, server_default=func.current_date())


class HospitalAlias(Base):
    __tablename__ = "hospital_aliases"

    pts_name: Mapped[str] = mapped_column(Text, primary_key=True)  # store stripped + lowercased, as the code does
    ghost_name: Mapped[str] = mapped_column(Text)


class TimeAdjustment(Base):
    __tablename__ = "time_adjustments"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    address: Mapped[str] = mapped_column(Text)
    minutes: Mapped[int] = mapped_column(Integer)  # "time adjust" column