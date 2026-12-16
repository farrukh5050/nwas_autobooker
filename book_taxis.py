import os
import random
import requests
from datetime import datetime, timedelta
from dotenv import load_dotenv
from pytz import timezone
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from database.db_conn import service_date
from database.pg_models import Booking
from database.pg_models.enums import BookingStatus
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


def claim_booking(jrny_ids, replacement=False):
    """Commit the intent to book BEFORE calling Autocab.

    Returns (booking_row_id, None) when this caller may submit, otherwise (None, reason).
    """
    ids = _ids(jrny_ids)
    day = service_date()
    try:
        with session_scope() as db:
            # One claim at a time per day, so overlap checks cannot race each other.
            db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": day.toordinal()})
            live = db.execute(
                select(Booking.id, Booking.jrny_ids, Booking.status).where(
                    Booking.service_date == day,
                    Booking.status.in_(LIVE),
                    Booking.jrny_ids.overlap(ids),
                )
            ).all()
            for _, members, status in live:
                if members == ids:
                    return None, "duplicate_group" if status == BookingStatus.BOOKED else "outstanding_booking"
            if any(status != BookingStatus.BOOKED for _, _, status in live):
                return None, "outstanding_booking"
            if live and not replacement:
                return None, "overlaps_live_booking"

            failed_before = db.scalar(
                select(func.count()).select_from(Booking).where(
                    Booking.service_date == day,
                    Booking.jrny_ids == ids,
                    Booking.status == BookingStatus.FAILED,
                )
            )
            booking = Booking(
                service_date=day,
                status=BookingStatus.PENDING,
                jrny_ids=ids,
                attempts=failed_before + 1,
                replaces_id=max((b for b, _, _ in live), default=None),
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
    cutoff = datetime.now(timezone("UTC")) - STALE_AFTER
    with session_scope() as db:
        rows = db.execute(
            update(Booking)
            .where(Booking.status == BookingStatus.PENDING, Booking.created_at < cutoff)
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


class FakeResponse:
    def __init__(self):
        self.status_code = 200
        self.text = "OK"
        self._booking_id = random.randint(100000, 999999)

    def json(self):
        return {
            "bookingId": self._booking_id
        }


def make_booking(run_data, replacement=False):
    dry_run = is_dry_run()

    payload = {
        "capabilities": run_data.get("capabilities", []),
        "companyId": int(run_data.get("companyId", COMPANY_ID)),
        "customerId": run_data.get("customerId", CUSTOMER_ID),
        "pickup": run_data["pickup"],
        "vias": run_data.get("vias", []),
        "destination": run_data["destination"],
        "driverNote": (
            run_data.get(
                "driverNote",
                "PLEASE GO INSIDE / PLEASE KNOCK ON DOOR",
            )
            or "PLEASE GO INSIDE / PLEASE KNOCK ON DOOR"
        )[:250],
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

    # Stop before HTTP requests or local booking-log access.
    if dry_run:
        print("Dry run mode. No HTTP requests or local booking-log access.")
        return {
            "status": None,
            "reason": "dry_run",
            "bookingId": None,
            "jrny_ids": jrny_ids,
            "status_code": None,
            "raw": None,
        }

    if not _ids(jrny_ids):
        return _result("error", "invalid_journey_ids", jrny_ids)

    row_id, blocked = claim_booking(jrny_ids, replacement)
    if blocked == "duplicate_group":
        print("Skipping an already booked group.")
        return _result("skipped", blocked, jrny_ids)
    if blocked:
        print(f"Booking held ({blocked}).")
        ids = _text(_ids(jrny_ids))
        send_alert(
            "Booking held",
            f"Journeys {ids} were NOT booked ("
            + (
                "they overlap a live booking. Cancel or accept the old one, then run: "
                f"python resolve_booking.py release {ids}"
                if blocked == "overlaps_live_booking"
                else "a booking for them has an unknown outcome. Run: python resolve_booking.py list"
            )
            + ").",
        )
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
