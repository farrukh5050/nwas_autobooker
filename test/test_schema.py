import os
import subprocess
import sys

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")

JOURNEY = (
    "INSERT INTO journeys (jrny_id, service_date, run, cost_center, name, from_address, to_address, formatted_time) "
    "VALUES (1, :d, 'Run 1', 'STC1', 'SYNTHETIC', 'A', 'B', now())"
)
EVENT = (
    "INSERT INTO journey_events (service_date, cost_center, jrny_id, event_type, event_time) "
    "VALUES ('2030-01-15', 'STC1', 1, :t, '2030-01-15 10:00+00')"
)


def alembic(*args):
    subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        check=True,
        env={**os.environ, "DATABASE_URL": URL, "DB_SSLMODE": os.getenv("DB_SSLMODE", "prefer")},
    )


@pytest.fixture(scope="module")
def engine():
    assert "test" in (make_url(URL).database or ""), "Refusing: database name must contain 'test'."
    alembic("upgrade", "head")
    eng = create_engine(URL.replace("postgresql://", "postgresql+psycopg://", 1))
    yield eng
    with eng.begin() as c:
        c.execute(text("TRUNCATE journeys, journey_events, bookings CASCADE"))
    eng.dispose()
    alembic("downgrade", "base")


@pytest.fixture(autouse=True)
def clean(engine):
    with engine.begin() as c:
        c.execute(text("TRUNCATE journeys, journey_events, bookings RESTART IDENTITY CASCADE"))


def test_journey_unique_per_service_date(engine):
    with engine.begin() as c:
        c.execute(text(JOURNEY), {"d": "2030-01-15"})
        c.execute(text(JOURNEY), {"d": "2030-01-16"})  # other date is fine
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            c.execute(text(JOURNEY), {"d": "2030-01-15"})


def test_event_dedupe_includes_type(engine):
    with engine.begin() as c:
        c.execute(text(EVENT), {"t": "time_change"})
        c.execute(text(EVENT), {"t": "cancelled"})  # same journey and time, different type
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            c.execute(text(EVENT), {"t": "cancelled"})


def test_booking_journey_ids_and_unique_autocab_id(engine):
    with engine.begin() as c:
        c.execute(text("INSERT INTO bookings (service_date, autocab_booking_id, jrny_ids) VALUES ('2030-01-15', 555, '{1,2}')"))
        assert c.scalar(text("SELECT count(*) FROM bookings WHERE jrny_ids = '{1,2}'")) == 1
        assert c.scalar(text("SELECT count(*) FROM bookings WHERE jrny_ids @> '{1}'")) == 1
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            c.execute(text("INSERT INTO bookings (service_date, autocab_booking_id) VALUES ('2030-01-15', 555)"))


def test_one_live_booking_per_group(engine):
    ins = "INSERT INTO bookings (service_date, jrny_ids, status) VALUES ('2030-01-15', '{1,2}', CAST(:s AS booking_status))"
    with engine.begin() as c:
        c.execute(text(ins), {"s": "pending"})
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            c.execute(text(ins), {"s": "uncertain"})  # a second live claim for the same group
    with engine.begin() as c:
        c.execute(text(ins), {"s": "failed"})  # failed is not live
        c.execute(text("UPDATE bookings SET status = 'cancelled' WHERE status = 'pending'"))
        c.execute(text(ins), {"s": "pending"})  # allowed once the earlier one is cancelled
