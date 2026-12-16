"""Resolve held or uncertain bookings. Run it against the live database after checking Autocab.

  python resolve_booking.py list
  python resolve_booking.py booked <row_id> <autocab_booking_id>   # it does exist in Autocab
  python resolve_booking.py failed <row_id>                        # it does not exist: journeys retry
  python resolve_booking.py cancelled <row_id>                     # you cancelled it in Autocab
  python resolve_booking.py release <journey_id> [<journey_id> ...]  # retry today's held journeys
"""
import sys

from sqlalchemy import select, update

from database.db_conn import service_date
from database.pg_models import Booking, Journey, JourneyEvent, JourneyStatus
from database.pg_models.enums import BookingStatus, EventStatus
from database.postgres import session_scope


def move_held(db, day, ids, journey_status, event_status):
    """Take journeys and events for these ids out of HELD."""
    db.execute(
        update(Journey)
        .where(Journey.service_date == day, Journey.jrny_id.in_(ids), Journey.status == JourneyStatus.HELD)
        .values(status=journey_status)
    )
    db.execute(
        update(JourneyEvent)
        .where(JourneyEvent.service_date == day, JourneyEvent.jrny_id.in_(ids), JourneyEvent.status == EventStatus.HELD)
        .values(status=event_status)
    )


def main(argv):
    cmd, args = (argv[0] if argv else ""), argv[1:]
    with session_scope() as db:
        if cmd == "list":
            for b in db.scalars(
                select(Booking)
                .where(Booking.status.in_([BookingStatus.PENDING, BookingStatus.UNCERTAIN]))
                .order_by(Booking.id)
            ):
                print(f"booking row {b.id}  {b.service_date}  {b.status.value}  {b.last_error}  journeys {list(b.jrny_ids)}")
            for day, jid in db.execute(
                select(Journey.service_date, Journey.jrny_id).where(Journey.status == JourneyStatus.HELD)
            ):
                print(f"held journey {jid}  {day}")
        elif cmd == "release" and args:
            move_held(db, service_date(), [int(a) for a in args], JourneyStatus.PENDING, EventStatus.PENDING)
            print("released")
        elif cmd in ("booked", "failed", "cancelled") and args:
            b = db.get(Booking, int(args[0]))
            ok = {
                "booked": (BookingStatus.PENDING, BookingStatus.UNCERTAIN),
                "failed": (BookingStatus.PENDING, BookingStatus.UNCERTAIN),
                "cancelled": (BookingStatus.BOOKED, BookingStatus.UNCERTAIN),
            }[cmd]
            if b is None or b.status not in ok:
                sys.exit(f"Booking row {args[0]} not found or not in a state that allows '{cmd}'.")
            if cmd == "booked":
                b.status, b.autocab_booking_id, b.last_error = BookingStatus.BOOKED, int(args[1]), None
                move_held(db, b.service_date, list(b.jrny_ids), JourneyStatus.BOOKED, EventStatus.DONE)
            elif cmd == "failed":
                b.status = BookingStatus.FAILED
                move_held(db, b.service_date, list(b.jrny_ids), JourneyStatus.PENDING, EventStatus.PENDING)
            else:
                b.status = BookingStatus.CANCELLED
            print(f"booking row {b.id} -> {b.status.value}")
        else:
            sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
