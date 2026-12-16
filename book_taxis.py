import os
import requests
from datetime import datetime, timedelta
from dotenv import load_dotenv
from pytz import timezone
from sqlalchemy import func, select, text, update, or_
from sqlalchemy.exc import IntegrityError
from database.db_conn import service_date
from database.pg_models import Booking, Journey, JourneyEvent, JourneyStatus
from database.pg_models.enums import BookingStatus, EventStatus, EventType
from database.postgres import session_scope
from send_email import send_alert

load_dotenv()

AUTOCAB_API_KEY = str(os.getenv("AUTOCAB_API_KEY"))
COMPANY_ID = int(os.getenv("COMPANY_ID", "1"))
CUSTOMER_ID = os.getenv("CUSTOMER_ID")

def parse_int_list(value):
    if not value:
        return []
    return [int(x.strip()) for x in value.strip().strip("[]").split(",") if x.strip().isdigit()]


FORBIDDEN_DRIVERS = parse_int_list(os.getenv("FORBIDDEN_DRIVERS", "1361,6355"))
REQUESTED_DRIVERS = parse_int_list(os.getenv("REQUESTED_DRIVERS", ""))
FORBIDDEN_VEHICLES = parse_int_list(os.getenv("FORBIDDEN_VEHICLES", "2412,3689,4312"))
REQUESTED_VEHICLES = parse_int_list(os.getenv("REQUESTED_VEHICLES", ""))


booking_url = "https://autocab-api.azure-api.net/booking/v1/booking"
session = requests.Session()
session.headers.update(
    {
        "Content-Type": "application/json",
        "Cache-Control": "no-cache",
        "Ocp-Apim-Subscription-Key": AUTOCAB_API_KEY,
    }
)

def is_dry_run():
    """Default to dry-run and reject invalid configuration."""
    value = os.getenv("DRY_RUN", "true").strip().lower()

    if value in {"true", "1", "yes"}:
        return True

    if value in {"false", "0", "no"}:
        return False

    raise ValueError(
        f"Invalid DRY_RUN value: {value}\n" 
        "DRY_RUN must be true/false, 1/0, or yes/no.")


LIVE = (BookingStatus.PENDING, BookingStatus.BOOKED, BookingStatus.UNCERTAIN)
STALE_AFTER = timedelta(minutes=5)  # a claim older than this was left by a dead process (POST timeout is 10s)


def _ids(jrny_ids):
    return sorted({int(j) for j in jrny_ids if str(j).strip().isdigit()})


def _text(ids):
    return ", ".join(str(i) for i in ids)


def claim_booking(jrny_ids, replacement=False, *, cost_center="", original_booking_id=None, event_ids=()):
    """Commit the intent to book BEFORE calling Autocab.

    Returns (booking_row_id, None) when this caller may submit, otherwise (None, reason).
    """
    ids = _ids(jrny_ids)
    day = service_date()
    if not ids:
        return None, "invalid_journey_ids"
    try:
        with session_scope() as db:
            # One claim at a time per day, so overlap checks cannot race each other.
            db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": day.toordinal()})
            if cost_center:
                source = db.scalars(select(Journey).where(
                    Journey.service_date == day, Journey.cost_center == cost_center, Journey.jrny_id.in_(ids),
                ).with_for_update()).all()
                if {j.jrny_id for j in source} != set(ids) or any(
                    j.status in (JourneyStatus.CANCELLED, JourneyStatus.ABORTED) for j in source
                ):
                    return None, "inactive_source_journey"
            original = db.get(Booking, original_booking_id) if original_booking_id else None
            if replacement:
                if (original is None or original.service_date != day
                        or original.status != BookingStatus.CANCELLED
                        or original.cost_center != cost_center
                        or not set(ids).issubset(original.jrny_ids)):
                    return None, "original_cancellation_unconfirmed"
                events = db.scalars(select(JourneyEvent).where(
                    JourneyEvent.id.in_(list(event_ids)), JourneyEvent.service_date == day,
                    JourneyEvent.cost_center == cost_center, JourneyEvent.original_booking_id == original.id,
                    JourneyEvent.event_type == EventType.REBOOK, JourneyEvent.status == EventStatus.PENDING,
                )).all()
                latest_key = db.scalar(select(JourneyEvent.source_key).where(
                    JourneyEvent.original_booking_id == original.id, JourneyEvent.event_type == EventType.REBOOK,
                ).order_by(JourneyEvent.id.desc()).limit(1))
                if ({e.jrny_id for e in events} != set(ids)
                        or {e.source_key for e in events} != {latest_key}):
                    return None, "invalid_replacement_events"
            live = db.execute(
                select(Booking.id, Booking.jrny_ids, Booking.status).where(
                    Booking.service_date == day,
                    Booking.status.in_(LIVE),
                    or_(Booking.cost_center == cost_center, Booking.cost_center == "", cost_center == ""),
                    or_(Booking.jrny_ids.overlap(ids), Booking.jrny_ids == []),
                )
            ).all()
            for _, members, status in live:
                if members == ids:
                    return None, "duplicate_group" if status == BookingStatus.BOOKED else "outstanding_booking"
            if any(status != BookingStatus.BOOKED for _, _, status in live):
                return None, "outstanding_booking"
            if live:
                return None, "overlaps_live_booking"

            failed_before = db.scalar(
                select(func.count()).select_from(Booking).where(
                    Booking.service_date == day,
                    Booking.jrny_ids == ids,
                    Booking.cost_center == cost_center,
                    Booking.status == BookingStatus.FAILED,
                )
            )
            booking = Booking(
                service_date=day,
                status=BookingStatus.PENDING,
                jrny_ids=ids,
                attempts=failed_before + 1,
                replaces_id=original_booking_id,
                cost_center=cost_center,
                source_event_ids=list(event_ids),
            )
            db.add(booking)
            db.flush()
            return booking.id, None
    except IntegrityError:  # the unique index caught a concurrent identical claim
        return None, "outstanding_booking"


def finish_booking(row_id, status, autocab_id=None, reason=None):
    with session_scope() as db:
        db.execute(
            update(Booking)
            .where(Booking.id == row_id)
            .values(status=status, autocab_booking_id=autocab_id, last_error=reason)
        )


def recover_stale_bookings():
    """A claim left PENDING by a dead process may already be in Autocab: mark it uncertain and alert."""
    if is_dry_run():
        return 0
    cutoff = datetime.now(timezone("UTC")) - STALE_AFTER
    with session_scope() as db:
        rows = db.execute(
            update(Booking)
            .where(Booking.service_date == service_date(), Booking.status == BookingStatus.PENDING, Booking.created_at < cutoff)
            .values(status=BookingStatus.UNCERTAIN, last_error="stale_pending")
            .returning(Booking.id, Booking.jrny_ids)
        ).all()
    for row_id, ids in rows:
        send_alert(
            "Booking outcome unknown",
            f"Journeys {_text(ids)} (booking row {row_id}): the worker stopped before confirming the booking. "
            "Check Autocab, then run: python resolve_booking.py list",
        )
    return len(rows)


def _result(status, reason, jrny_ids, booking_id=None, status_code=None):
    return {
        "status": status,
        "reason": reason,
        "bookingId": booking_id,
        "jrny_ids": jrny_ids,
        "status_code": status_code,
        "raw": None,
    }


def _uncertain(row_id, jrny_ids, reason, status_code=None):
    # Never print exception details: they can contain request information.
    print(f"Autocab booking outcome unknown ({reason}); held for review.")
    finish_booking(row_id, BookingStatus.UNCERTAIN, reason=reason)
    send_alert(
        "Booking outcome unknown",
        f"Journeys {_text(_ids(jrny_ids))}: Autocab gave no confirmed answer ({reason}). "
        "Check Autocab, then run: python resolve_booking.py list",
    )
    return _result("held", reason, jrny_ids, status_code=status_code)


def make_booking(run_data, replacement=False):
    dry_run = is_dry_run()

    driver_note = run_data.get("driverNote")
    if not isinstance(driver_note, str) or not driver_note.strip() or driver_note.strip().lower() == "nan":
        driver_note = "PLEASE GO INSIDE / PLEASE KNOCK ON DOOR"
    payload = {
        "capabilities": run_data.get("capabilities", []),
        "companyId": int(run_data.get("companyId", COMPANY_ID)),
        "customerId": run_data.get("customerId", CUSTOMER_ID),
        "pickup": run_data["pickup"],
        "vias": run_data.get("vias", []),
        "destination": run_data["destination"],
        "driverNote": driver_note[:250],
        "name": run_data.get("name", "AUTO BOOKING"),
        "pickupDueTime": run_data.get(
            "pickupDueTime",
            datetime.now().isoformat(),
        ),
        "yourReferences": run_data.get(
            "yourReferences",
            {"yourReference1": ""},
        ),
        "telephoneNumber": run_data.get("telephoneNumber", ""),
        "officeNote": run_data.get("officeNote", ""),
        "hold": run_data.get("hold", True),
        "driverConstraints": run_data.get(
            "driverConstraints",
            {
                "forbiddenDrivers": FORBIDDEN_DRIVERS.copy(),
                "requestedDrivers": REQUESTED_DRIVERS.copy(),
            },
        ),
        "vehicleConstraints": run_data.get(
            "vehicleConstraints",
            {
                "forbiddenVehicles": FORBIDDEN_VEHICLES.copy(),
                "requestedVehicles": REQUESTED_VEHICLES.copy(),
            },
        ),
    }

    reference = payload["yourReferences"]["yourReference1"]
    jrny_ids = [
        value.strip()
        for value in reference.split("+")
        if value.strip()
    ]

    if not jrny_ids:
        return {
            "status": "error",
            "reason": "missing_journey_ids",
            "bookingId": None,
            "jrny_ids": [],
            "status_code": None,
            "raw": None,
        }

    # Stop before claims, HTTP mutations, or status changes.
    if dry_run:
        print("DRY RUN: Autocab booking creation prevented.")
        return {
            "status": None,
            "reason": "dry_run",
            "bookingId": None,
            "jrny_ids": jrny_ids,
            "status_code": None,
            "raw": None,
        }

    if len(_ids(jrny_ids)) != len(set(jrny_ids)):
        return _result("error", "invalid_journey_ids", jrny_ids)

    row_id, blocked = claim_booking(
        jrny_ids, replacement, cost_center=run_data.get("_cost_center", ""),
        original_booking_id=run_data.get("_original_booking_id"),
        event_ids=run_data.get("_event_ids", []),
    )
    if blocked == "duplicate_group":
        print("Skipping an already booked group.")
        return _result("skipped", blocked, jrny_ids)
    if blocked:
        print(f"Booking held ({blocked}).")
        send_alert("Booking held", f"Journeys {_text(_ids(jrny_ids))} were NOT booked ({blocked}). "
                   "Check Autocab, then run: python resolve_booking.py list")
        return _result("held", blocked, jrny_ids)

    try:
        response = session.post(booking_url, json=payload, timeout=10)
    except requests.exceptions.RequestException:
        return _uncertain(row_id, jrny_ids, "request_exception")

    code = response.status_code
    if code not in (200, 201):
        print(f"Autocab booking request returned HTTP {code}.")
        if 400 <= code < 500 and code != 408:  # clearly rejected, safe to retry later
            finish_booking(row_id, BookingStatus.FAILED, reason=f"http_{code}")
            return _result("error", "http_error", jrny_ids, status_code=code)
        return _uncertain(row_id, jrny_ids, f"http_{code}", code)  # 5xx/408: it may have been accepted

    try:
        data = response.json()
    except ValueError:
        return _uncertain(row_id, jrny_ids, "bad_json", code)

    booking_id = (data.get("bookingId") or data.get("id")) if isinstance(data, dict) else None
    try:
        autocab_id = int(booking_id)
    except (TypeError, ValueError):
        return _uncertain(row_id, jrny_ids, "missing_booking_id", code)

    finish_booking(row_id, BookingStatus.BOOKED, autocab_id=autocab_id)
    return _result("booked", None, jrny_ids, booking_id, code)
