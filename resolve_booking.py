"""Resolve held or uncertain bookings. Run it against the live database after checking Autocab.

  python resolve_booking.py list
  python resolve_booking.py booked <row_id> <autocab_booking_id>   # it does exist in Autocab
  python resolve_booking.py failed <row_id>                        # it does not exist: journeys retry
  python resolve_booking.py cancelled <row_id>                     # you cancelled it in Autocab
  python resolve_booking.py release <journey_row_id> [...]  # retry today's exact held journey rows
  python resolve_booking.py retry-event <event_id>         # retry a checked held event
  python resolve_booking.py done-event <event_id>          # confirm a checked held amendment
  python resolve_booking.py memberships <row_id> <cost_center> <journey_id> [...]  # recover from verified records
"""
import sys

from sqlalchemy import select, update

from database.db_conn import service_date
from database.pg_models import Booking, Journey, JourneyEvent, JourneyStatus
from database.pg_models.enums import BookingStatus, EventStatus, EventType
from database.postgres import session_scope


def move_held(db, booking, journey_status, event_status):
    """Resolve only this booking's held source work, never unrelated events."""
    db.execute(update(Journey).where(
        Journey.service_date == booking.service_date, Journey.cost_center == booking.cost_center,
        Journey.jrny_id.in_(booking.jrny_ids), Journey.status == JourneyStatus.HELD,
    ).values(status=journey_status))
    db.execute(update(JourneyEvent).where(
        JourneyEvent.id.in_(booking.source_event_ids), JourneyEvent.service_date == booking.service_date,
        JourneyEvent.event_type == EventType.REBOOK, JourneyEvent.status == EventStatus.HELD,
    ).values(status=event_status))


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
                select(Journey.service_date, Journey.id).where(Journey.status == JourneyStatus.HELD)
            ):
                print(f"held journey row {jid}  {day}")
            for e in db.scalars(select(JourneyEvent).where(JourneyEvent.status == EventStatus.HELD)):
                print(f"held event {e.id}  {e.service_date}  {e.event_type.value}  original booking row {e.original_booking_id}")
        elif cmd == "release" and args:
            db.execute(update(Journey).where(
                Journey.service_date == service_date(), Journey.id.in_([int(a) for a in args]),
                Journey.status == JourneyStatus.HELD,
            ).values(status=JourneyStatus.PENDING))
            print("released")
        elif cmd in ("retry-event", "done-event") and len(args) == 1:
            event = db.get(JourneyEvent, int(args[0]))
            if event is None or event.status != EventStatus.HELD:
                sys.exit("Event not found or not held.")
            if cmd == "done-event" and event.event_type != EventType.TIME_CHANGE:
                sys.exit("Confirm a cancellation via the original booking row; rebooks resolve via their booking row.")
            event.status = EventStatus.PENDING if cmd == "retry-event" else EventStatus.DONE
            print(f"event {event.id} -> {event.status.value}")
        elif cmd == "memberships" and len(args) >= 3:
            b = db.get(Booking, int(args[0]))
            ids = sorted({int(i) for i in args[2:]})
            if b is None or (b.jrny_ids and b.cost_center) or not ids:
                sys.exit("Only a booking with missing memberships or unknown cost centre can be recovered.")
            b.cost_center, b.jrny_ids = args[1], ids
            print(f"booking row {b.id}: verified memberships recorded")
        elif cmd in ("booked", "failed", "cancelled") and args:
            if len(args) != (2 if cmd == "booked" else 1):
                sys.exit(__doc__)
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
                move_held(db, b, JourneyStatus.BOOKED, EventStatus.DONE)
            elif cmd == "failed":
                b.status = BookingStatus.FAILED
                move_held(db, b, JourneyStatus.PENDING, EventStatus.PENDING)
            else:
                b.status, b.last_error = BookingStatus.CANCELLED, None
                db.execute(update(JourneyEvent).where(
                    JourneyEvent.original_booking_id == b.id,
                    JourneyEvent.event_type.in_([EventType.CANCELLED, EventType.ABORTED]),
                    JourneyEvent.status.in_([EventStatus.PENDING, EventStatus.HELD]),
                ).values(status=EventStatus.DONE))
            print(f"booking row {b.id} -> {b.status.value}")
        else:
            sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
