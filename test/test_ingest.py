import os
import subprocess
import sys
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest
import requests
from sqlalchemy import text
from sqlalchemy.engine import make_url

URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")

DAY1, DAY2 = date(2030, 7, 15), date(2030, 7, 16)  # July = BST


def alembic(*args):
    subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        check=True,
        env={**os.environ, "DATABASE_URL": URL, "DB_SSLMODE": os.getenv("DB_SSLMODE", "prefer")},
    )


@pytest.fixture(scope="module")
def db():
    assert "test" in (make_url(URL).database or ""), "Refusing: database name must contain 'test'."
    mp = pytest.MonkeyPatch()
    mp.setenv("DATABASE_URL", URL)
    mp.setenv("DB_SSLMODE", os.getenv("DB_SSLMODE", "prefer"))
    alembic("upgrade", "head")
    from database import db_conn, postgres

    assert "test" in (postgres.engine.url.database or ""), "Refusing: app engine is not the scratch DB."
    yield db_conn
    postgres.engine.dispose()
    alembic("downgrade", "base")
    mp.undo()


@pytest.fixture(autouse=True)
def clean(db):
    from database import postgres

    with postgres.engine.begin() as c:
        c.execute(text("TRUNCATE journeys, journey_events, bookings, hospital_aliases, time_adjustments, address_cache RESTART IDENTITY CASCADE"))


def logsheet(*ids):
    head = {
        "jrny id": "STC1", "cost_center": "STC1", "run": "Run 1", "name": "", "from": "", "to": "",
        "esc": "", "mob": "", "notes": "", "phone no": "",
        "formatted_time": "2030-07-15T09:30:00+00:00",
    }
    # First row per cost centre is dropped by save_to_db, as in production.
    return pd.DataFrame([head] + [{**head, "jrny id": str(i), "name": "SYNTHETIC"} for i in ids])


def test_repeat_ingestion_is_stable(db, monkeypatch):
    monkeypatch.setattr(db, "service_date", lambda: DAY1)
    assert db.save_to_db(logsheet(1, 2)) == 2
    assert db.save_to_db(logsheet(1, 2)) == 0
    assert len(db.load_pending(db.JOURNEYS)) == 2


def test_service_dates_are_isolated(db, monkeypatch):
    monkeypatch.setattr(db, "service_date", lambda: DAY1)
    db.save_to_db(logsheet(1))
    monkeypatch.setattr(db, "service_date", lambda: DAY2)
    assert db.save_to_db(logsheet(1)) == 1  # same journey id, new day
    db.mark_jrny_ids_booked(db.JOURNEYS, [1], "booked")
    assert db.load_pending(db.JOURNEYS).empty  # day 2 done
    monkeypatch.setattr(db, "service_date", lambda: DAY1)
    assert len(db.load_pending(db.JOURNEYS)) == 1  # day 1 untouched


def test_times_come_back_in_london_time(db, monkeypatch):
    monkeypatch.setattr(db, "service_date", lambda: DAY1)
    db.save_to_db(logsheet(1))
    assert db.load_pending(db.JOURNEYS).loc[0, "formatted_time"] == "2030-07-15T10:30:00+01:00"


def test_updates_dedupe_and_complete(db, monkeypatch):
    monkeypatch.setattr(db, "service_date", lambda: DAY1)
    df = pd.DataFrame([
        {"jrny id": "5", "time": "10:30 08:40 R", "cost_center": "STC1", "run": "Run 1"},
        {"jrny id": "6", "time": "11:00", "cost_center": "STC1", "run": "Run 1"},
        {"jrny id": "CANCELLED", "time": "", "cost_center": "STC1", "run": "Run 1"},
    ])
    assert db.save_updates_to_db(df) == 2
    assert db.save_updates_to_db(df) == 0
    assert sorted(db.load_pending(db.UPDATES)["type"]) == ["CANCELLED", "R"]
    db.mark_jrny_ids_booked(db.UPDATES, [5, 6], "updated")
    assert db.load_pending(db.UPDATES).empty


def test_rules_from_database(db):
    from database import postgres, reference

    reference._cache.clear()
    with postgres.engine.begin() as c:
        c.execute(text("INSERT INTO hospital_aliases (pts_name, ghost_name) VALUES ('royal', 'ROYAL SHORT'), ('royal oldham', 'ROYAL OLDHAM LONG')"))
        c.execute(text("INSERT INTO time_adjustments (name, address, minutes) VALUES ('MR SYNTH', '1 test st', 15)"))
    assert reference.apply_ghost_name("Royal Oldham Hospital") == "ROYAL OLDHAM LONG"  # longest match wins
    assert reference.apply_ghost_name("ROYAL") == "ROYAL SHORT"
    assert reference.apply_ghost_name("Elsewhere") == "Elsewhere"
    assert reference.apply_ghost_name(None) is None
    assert reference.get_time_adjustment("MR SYNTH") == ("1 test st", 15)
    assert reference.get_time_adjustment("nobody") is None
    reference._cache.clear()


def test_address_cache_roundtrip(db):
    import get_address_from_ghost as ghost

    result = {
        "text": "1 TEST ST", "coordinate": {"latitude": 53.5, "longitude": -2.2},
        "zone": {"id": 7, "name": "ZONE"}, "postCode": "M1 1AA", "town": "TOWN",
    }
    assert ghost.db_lookup(["a", "b"]) == (None, set())
    ghost.db_insert("a", result)
    ghost.db_insert("a", {**result, "town": "NEWTOWN"})  # upsert replaces
    cached, present = ghost.db_lookup(["a", "b"])
    assert present == {"a"} and cached["town"] == "NEWTOWN" and cached["coordinate"]["latitude"] == 53.5
    ghost.db_touch(["a"])


def test_held_journeys_are_not_reloaded(db, monkeypatch):
    monkeypatch.setattr(db, "service_date", lambda: DAY1)
    db.save_to_db(logsheet(1))
    db.mark_jrny_ids_booked(db.JOURNEYS, [1], "held")
    assert db.load_pending(db.JOURNEYS).empty


# ---------------- booking lifecycle
class Resp:
    def __init__(self, code, data=None):
        self.status_code, self._data = code, data

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


class FakeSession:
    def __init__(self, *outcomes):
        self.outcomes, self.calls = list(outcomes), 0

    def post(self, url, json=None, timeout=None):
        self.calls += 1
        out = self.outcomes.pop(0)  # IndexError if POST is called more often than the test expects
        if isinstance(out, Exception):
            raise out
        return out


@pytest.fixture
def booking(db, monkeypatch):
    import book_taxis

    alerts = []
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setattr(book_taxis, "service_date", lambda: DAY1)
    monkeypatch.setattr(book_taxis, "send_alert", lambda subject, message: alerts.append(subject))

    def run(*outcomes, ids="1+2", **kwargs):
        fake = FakeSession(*outcomes)
        monkeypatch.setattr(book_taxis, "session", fake)
        payload = {
            "pickup": {"address": {"text": "SYNTHETIC PICKUP"}},
            "destination": {"address": {"text": "SYNTHETIC DESTINATION"}},
            "pickupDueTime": "2030-07-15T10:00:00+01:00",
            "yourReferences": {"yourReference1": ids},
        }
        return book_taxis.make_booking(payload, **kwargs), fake.calls

    return SimpleNamespace(mod=book_taxis, run=run, alerts=alerts)


def rows():
    from database import postgres

    with postgres.engine.begin() as c:
        return [
            tuple(r)
            for r in c.execute(text("SELECT CAST(status AS text), autocab_booking_id, jrny_ids, last_error FROM bookings ORDER BY id"))
        ]


def test_booking_is_claimed_then_recorded_and_not_repeated(booking, monkeypatch):
    import update_booking_time

    result, calls = booking.run(Resp(200, {"bookingId": 555}))
    assert (result["status"], calls) == ("booked", 1)
    assert rows() == [("booked", 555, [1, 2], None)]
    monkeypatch.setattr(update_booking_time, "service_date", lambda: DAY1)
    assert update_booking_time.get_todays_bookings() == {"555": ["j_id 1", "j_id 2"]}
    result, calls = booking.run()  # same group again: no POST
    assert (result["status"], result["reason"], calls) == ("skipped", "duplicate_group", 0)


def test_timeout_is_uncertain_and_never_resubmitted(booking):
    result, calls = booking.run(requests.exceptions.Timeout())
    assert (result["status"], calls) == ("held", 1)
    result, calls = booking.run()  # a retry must not reach Autocab
    assert (result["status"], result["reason"], calls) == ("held", "outstanding_booking", 0)
    assert rows() == [("uncertain", None, [1, 2], "request_exception")]
    assert booking.alerts == ["Booking outcome unknown", "Booking held"]


@pytest.mark.parametrize(
    "response, reason",
    [(Resp(502), "http_502"), (Resp(200, {}), "missing_booking_id"), (Resp(200), "bad_json")],
)
def test_unclear_answers_are_uncertain(booking, response, reason):
    result, _ = booking.run(response)
    assert result["status"] == "held"
    assert rows() == [("uncertain", None, [1, 2], reason)]


def test_clear_rejection_can_be_retried(booking):
    result, calls = booking.run(Resp(400))
    assert (result["status"], calls) == ("error", 1)
    result, calls = booking.run(Resp(200, {"bookingId": 556}))
    assert (result["status"], calls) == ("booked", 1)
    assert rows() == [("failed", None, [1, 2], "http_400"), ("booked", 556, [1, 2], None)]


def test_changed_group_is_held_unless_it_is_a_replacement(booking):
    from database import postgres

    booking.run(Resp(200, {"bookingId": 555}))
    result, calls = booking.run(ids="1+2+3")  # overlaps the live booking: no POST
    assert (result["status"], result["reason"], calls) == ("held", "overlaps_live_booking", 0)
    result, calls = booking.run(Resp(200, {"bookingId": 556}), ids="1+2+3", replacement=True)
    assert (result["status"], calls) == ("booked", 1)
    with postgres.engine.begin() as c:
        first_id = c.scalar(text("SELECT id FROM bookings WHERE autocab_booking_id = 555"))
        assert c.scalar(text("SELECT replaces_id FROM bookings WHERE autocab_booking_id = 556")) == first_id


def test_stale_claim_becomes_uncertain_and_blocks_a_repeat(booking):
    from database import postgres

    row_id, reason = booking.mod.claim_booking(["1", "2"])
    assert row_id and reason is None
    assert booking.mod.recover_stale_bookings() == 0  # a fresh claim is left alone
    with postgres.engine.begin() as c:
        c.execute(text("UPDATE bookings SET created_at = now() - interval '10 minutes'"))
    assert booking.mod.recover_stale_bookings() == 1
    assert rows() == [("uncertain", None, [1, 2], "stale_pending")]
    assert booking.mod.claim_booking(["1", "2"]) == (None, "outstanding_booking")  # after a restart


def test_second_claim_for_the_same_group_is_refused(booking):
    first, _ = booking.mod.claim_booking(["1", "2"])
    assert first is not None
    assert booking.mod.claim_booking(["2", "1"]) == (None, "outstanding_booking")


def test_group_with_missing_coordinates_is_held(db, monkeypatch):
    import here_routing_v8 as hr

    alerts = []
    monkeypatch.setattr(db, "service_date", lambda: DAY1)
    monkeypatch.setattr(hr, "send_alert", lambda subject, message: alerts.append(subject))
    db.save_to_db(logsheet(1, 2))
    group = pd.DataFrame({"jrny_id": [1, 2]})

    monkeypatch.setenv("DRY_RUN", "true")
    hr.hold_group(group, db.JOURNEYS, "test")  # dry run changes nothing
    assert len(db.load_pending(db.JOURNEYS)) == 2 and alerts == []

    monkeypatch.setenv("DRY_RUN", "false")
    hr.hold_group(group, db.JOURNEYS, "test")
    assert db.load_pending(db.JOURNEYS).empty and alerts == ["Booking held"]


# ---------------- cancellations
UPDATES_DF = pd.DataFrame([
    {"jrny id": "5", "time": "10:30 08:40 R", "cost_center": "STC1", "run": "Run 1"},
    {"jrny id": "6", "time": "11:00", "cost_center": "STC1", "run": "Run 1"},
    {"jrny id": "CANCELLED", "time": "", "cost_center": "STC1", "run": "Run 1"},
])


class FakeDeleteSession:
    def __init__(self, *codes):
        self.codes, self.calls = list(codes), 0

    def delete(self, url, headers=None, timeout=None):
        self.calls += 1
        return SimpleNamespace(status_code=self.codes.pop(0))


@pytest.fixture
def cancel_env(db, monkeypatch):
    import book_taxis
    import update_booking_time
    from database.pg_models.enums import BookingStatus

    monkeypatch.setenv("DRY_RUN", "false")
    for mod in (book_taxis, update_booking_time, db):
        monkeypatch.setattr(mod, "service_date", lambda: DAY1)

    def book(ids, autocab_id, **kwargs):
        row_id, reason = book_taxis.claim_booking(ids, **kwargs)
        assert reason is None
        book_taxis.finish_booking(row_id, BookingStatus.BOOKED, autocab_id=autocab_id)

    def cancel(*codes):
        fake = FakeDeleteSession(*codes)
        monkeypatch.setattr(update_booking_time, "session", fake)
        pending = db.load_pending(db.UPDATES)
        update_booking_time.process_cancel_jobs(
            pending[pending["type"] == "CANCELLED"], update_booking_time.get_todays_bookings()
        )
        return fake

    return SimpleNamespace(book=book, cancel=cancel, module=update_booking_time)


def test_latest_booking_is_chosen_by_creation_order(cancel_env):
    cancel_env.book(["1", "2"], 900)
    cancel_env.book(["2", "3"], 500, replacement=True)  # created later but has a lower Autocab id
    log = cancel_env.module.get_todays_bookings()
    assert cancel_env.module.get_booking_id_for_jid("j_id 2", log) == "500"
    assert cancel_env.module.get_booking_id_for_jid("j_id 1", log) == "900"
    assert cancel_env.module.get_booking_id_for_jid("j_id 9", log) is None


@pytest.mark.parametrize("code", [200, 404])  # 404: already gone in Autocab
def test_cancellation_is_recorded(cancel_env, db, code):
    cancel_env.book(["6", "7"], 700)
    db.save_updates_to_db(UPDATES_DF)
    assert cancel_env.cancel(code).calls == 1
    assert rows() == [("cancelled", 700, [6, 7], None)]
    assert list(db.load_pending(db.UPDATES)["type"]) == ["R"]


def test_failed_cancellation_stays_pending(cancel_env, db):
    cancel_env.book(["6", "7"], 700)
    db.save_updates_to_db(UPDATES_DF)
    cancel_env.cancel(500)
    assert rows() == [("booked", 700, [6, 7], None)]
    assert sorted(db.load_pending(db.UPDATES)["type"]) == ["CANCELLED", "R"]
