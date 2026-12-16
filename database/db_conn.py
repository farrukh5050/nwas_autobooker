import pandas as pd
import re
import hashlib
from contextlib import nullcontext
from datetime import datetime
import pytz
from sqlalchemy import select, update, or_, exists
from sqlalchemy.dialects.postgresql import insert as pg_insert
from database.postgres import session_scope
from database.pg_models import Booking, Journey, JourneyEvent, JourneyStatus
from database.pg_models.enums import BookingStatus, EventStatus, EventType

LIVE_BOOKINGS = (BookingStatus.PENDING, BookingStatus.BOOKED, BookingStatus.UNCERTAIN)

JRNY_ID_COLUMN = "jrny id"
RUN_COLUMN = "run"  
PHONE_COLUMN = "phone no"
uk_tz = pytz.timezone("Europe/London")
JOURNEYS, REBOOKS, UPDATES = "journeys", "rebooks", "updates"  # queue tokens

UPDATE_TYPE = {
    "R": EventType.TIME_CHANGE,
    "CANCELLED": EventType.CANCELLED,
    "ABORTED": EventType.ABORTED,
}
TYPE_NAME = {v: k for k, v in UPDATE_TYPE.items()} | {EventType.REBOOK: "REBOOK"}
JOURNEY_STATUS = {
    "booked": JourneyStatus.BOOKED,
    "skipped": JourneyStatus.SKIPPED,
    "error": JourneyStatus.FAILED,  # still retried, as before
    "held": JourneyStatus.HELD,
}
EVENT_STATUS = {
    "booked": EventStatus.DONE,
    "updated": EventStatus.DONE,
    "skipped": EventStatus.SKIPPED,
    "error": EventStatus.PENDING,
    "held": EventStatus.HELD,
}


def service_date():
    """The one date everything is scoped to (London)."""
    return datetime.now(uk_tz).date()


def extract_departure_time(t):
    try:
        # Convert to string and strip whitespace
        t = str(t).strip()

        # Extract the first valid HH:MM pattern (e.g., from '10:30 08:40 R')
        match = re.search(r"\b\d{1,2}:\d{2}\b", t)
        if match:
            time_str = match.group()
            dt = datetime.strptime(f"{get_today_date()} {time_str}", "%Y-%m-%d %H:%M")
            dt = pytz.timezone("Europe/London").localize(dt)
            return dt.isoformat()
    except Exception as e:
        print(f"Failed to parse time '{t}': {e}")
    return None


def extract_phone_numbers(value):
    text = str(value)

    # Match UK-style numbers with optional spaces
    numbers = re.findall(r"0\d(?:\s?\d){9,10}", text)

    if not numbers:
        return ""

    numbers = [num.replace(" ", "") for num in numbers]

    # Prefer mobile numbers (start with 07)
    mobiles = [num for num in numbers if num.startswith("07")]
    if mobiles:
        return mobiles[0]  # return the first mobile

    # Otherwise return the first valid number
    return numbers[0]


def format_time_string(raw_time):
    if not isinstance(raw_time, str):
        return None
    times = re.findall(r"\b\d{1,2}:\d{2}\b", raw_time)
    if not times:
        return None
    try:
        hour, minute = map(int, times[-1].split(":"))  # grab the last time
        current_date = service_date()
        dt = datetime.combine(current_date, datetime.min.time()).replace(
            hour=hour, minute=minute
        )
        dt = uk_tz.localize(dt)
        return dt.isoformat()
    except Exception as e:
        print(f"Time parse error for '{raw_time}': {e}")
        return None


def get_today_date():
    return service_date().isoformat()


def _s(row, key, limit=None):
    raw = row.get(key, "")
    value = "" if pd.isna(raw) else str(raw)
    return value[:limit] if limit else value


def _ts(value):
    """ISO string -> aware datetime, or None if unreadable."""
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return uk_tz.localize(dt) if dt.tzinfo is None else dt


def logsheet_rows(df):
    """Keep markers while identifying numeric journeys and their source status."""
    df = df.copy().fillna("")
    df.columns = df.columns.str.strip().str.lower()
    records = df.to_dict("records")
    for i, row in enumerate(records):
        jid = str(row.get(JRNY_ID_COLUMN, "")).strip()
        if not jid.isdigit() or not str(row.get("cost_center", "")).strip():
            continue
        following = records[i + 1] if i + 1 < len(records) else {}
        # A following numeric journey belongs to someone else.
        marker = "" if str(following.get(JRNY_ID_COLUMN, "")).strip().isdigit() else " ".join(map(str, following.values()))
        text = f"{row.get('status', '')} {row.get('time', '')} {marker}"
        match = re.search(r"\b(CANCELLED|ABORTED)\b", text, re.IGNORECASE)
        row["source_status"] = match.group().upper() if match else ""
        row["jrny_id"] = int(jid)
        yield row


def save_to_db(df: pd.DataFrame, _db=None) -> int:
    """Insert numeric journeys; persist cancellation even for existing rows."""
    if df is None or df.empty:
        return 0
    inserted = 0
    day = service_date()
    with (session_scope() if _db is None else nullcontext(_db)) as db:
        for row in logsheet_rows(df):
            when = _ts(row.get("formatted_time")) or _ts(extract_departure_time(row.get("time", "")))
            if when is None:
                print("Skipping a logsheet row with unreadable departure time.")
                continue
            state = JourneyStatus(row["source_status"].lower()) if row["source_status"] else JourneyStatus.PENDING
            values = dict(
                service_date=day, jrny_id=row["jrny_id"], cost_center=_s(row, "cost_center", 50),
                run=_s(row, "run", 100), name=_s(row, "name", 255),
                from_address=_s(row, "from"), to_address=_s(row, "to"),
                esc=_s(row, "esc", 50), mob=_s(row, "mob", 20), notes=_s(row, "notes"),
                phone_number=_s(row, PHONE_COLUMN, 50), formatted_time=when, status=state,
            )
            result = db.execute(pg_insert(Journey).values(**values)
                                .on_conflict_do_nothing(constraint="uq_journey_service_date").returning(Journey.id))
            inserted += len(result.all())
            if row["source_status"]:
                db.execute(update(Journey).where(
                    Journey.service_date == day, Journey.cost_center == values["cost_center"],
                    Journey.jrny_id == row["jrny_id"],
                ).values(status=state))
    return inserted


def matching_bookings(db, day, cost_center, ids):
    """Unknown legacy memberships also block work until reconciled."""
    return db.scalars(select(Booking).where(
        Booking.service_date == day, Booking.status.in_(LIVE_BOOKINGS),
        or_(Booking.cost_center == cost_center, Booking.cost_center == ""),
        or_(Booking.jrny_ids.overlap(list(ids)), Booking.jrny_ids == []),
    ).order_by(Booking.id)).all()


def save_updates_to_db(df: pd.DataFrame, _db=None) -> int:
    """Store exact source events; re-observing the current time is idempotent."""
    if df is None or df.empty:
        return 0
    inserted = 0
    day = service_date()
    with (session_scope() if _db is None else nullcontext(_db)) as db:
        for row in logsheet_rows(df):
            kind = row["source_status"]
            if not kind and re.search(r"\bR\b", str(row.get("time", "")), re.IGNORECASE):
                kind = "R"
            if not kind:
                continue
            when = _ts(format_time_string(row.get("time", ""))) or _ts(row.get("formatted_time"))
            if when is None:
                continue
            cc, jid = _s(row, "cost_center", 50), row["jrny_id"]
            original_id = None
            if kind == "R":
                latest = db.scalar(select(JourneyEvent).where(
                    JourneyEvent.service_date == day, JourneyEvent.cost_center == cc,
                    JourneyEvent.jrny_id == jid, JourneyEvent.event_type == EventType.TIME_CHANGE,
                ).order_by(JourneyEvent.id.desc()).limit(1))
                if latest and latest.event_time == when:
                    continue
                source_key = f"after:{latest.id if latest else 0}"
            else:
                matches = matching_bookings(db, day, cc, [jid])
                original_id = matches[-1].id if len(matches) == 1 else None
                source_key = f"booking:{original_id or 0}"
                db.execute(update(Journey).where(
                    Journey.service_date == day, Journey.cost_center == cc, Journey.jrny_id == jid,
                ).values(status=JourneyStatus(kind.lower())))
            result = db.execute(pg_insert(JourneyEvent).values(
                service_date=day, cost_center=cc, jrny_id=jid, event_type=UPDATE_TYPE[kind],
                event_time=when, source_key=source_key, original_booking_id=original_id,
            ).on_conflict_do_nothing(constraint="uq_journey_event").returning(JourneyEvent.id))
            inserted += len(result.all())
    return inserted


def save_rebooks_to_db(df: pd.DataFrame, _db=None) -> int:
    """Snapshot survivors for the specific booking affected by a cancellation."""
    if df is None or df.empty:
        return 0
    records = list(logsheet_rows(df))
    inserted = 0
    day = service_date()
    with (session_scope() if _db is None else nullcontext(_db)) as db:
        groups = {}
        for row in records:
            groups.setdefault((_s(row, "cost_center", 50), _s(row, "run", 100)), []).append(row)
        for (cc, run), rows in groups.items():
            cancelled = {r["jrny_id"] for r in rows if r["source_status"]}
            if not cancelled:
                continue
            for original in matching_bookings(db, day, cc, cancelled):
                if not original.jrny_ids or original.cost_center != cc:
                    continue  # Unknown legacy memberships require operator review.
                source_key = f"booking:{original.id}:cancel:" + ",".join(map(str, sorted(cancelled)))
                # The key is bounded even for unusually large source groups.
                source_key = hashlib.sha256(source_key.encode()).hexdigest()
                for row in rows:
                    if row["source_status"] or row["jrny_id"] not in original.jrny_ids:
                        continue
                    when = _ts(format_time_string(row.get("time", ""))) or _ts(row.get("formatted_time"))
                    if when is None:
                        continue
                    payload = {key: _s(row, source) for key, source in (
                        ("name", "name"), ("from_address", "from"), ("to_address", "to"),
                        ("esc", "esc"), ("mob", "mob"), ("notes", "notes"), ("phone_number", PHONE_COLUMN),
                    )}
                    payload["run"] = run
                    result = db.execute(pg_insert(JourneyEvent).values(
                        service_date=day, cost_center=cc, jrny_id=row["jrny_id"], event_type=EventType.REBOOK,
                        event_time=when, payload=payload, original_booking_id=original.id, source_key=source_key,
                    ).on_conflict_do_nothing(constraint="uq_journey_event").returning(JourneyEvent.id))
                    inserted += len(result.all())
    return inserted


def ingest_logsheet(df):
    """Expose source status, replacement snapshots and events atomically."""
    with session_scope() as db:
        journeys = save_to_db(df, db)
        rebooks = save_rebooks_to_db(df, db)
        updates = save_updates_to_db(df, db)
    return journeys, updates, rebooks


def mark_rows(queue, row_ids, status):
    """Update only the primary keys actually processed, within today's queue."""
    if not row_ids:
        return 0
    model = Journey if queue == JOURNEYS else JourneyEvent
    stmt = update(model).where(model.service_date == service_date(), model.id.in_(list(row_ids)))
    if model == JourneyEvent:
        types = [EventType.REBOOK] if queue == REBOOKS else list(UPDATE_TYPE.values())
        stmt = stmt.where(JourneyEvent.event_type.in_(types))
    else:
        stmt = stmt.where(Journey.status.not_in([JourneyStatus.CANCELLED, JourneyStatus.ABORTED]))
    with session_scope() as db:
        result = db.execute(stmt.values(status=(JOURNEY_STATUS if queue == JOURNEYS else EVENT_STATUS)[status]))
        return result.rowcount


def mark_jrny_ids_booked(queue, jrny_ids, status):
    """Legacy journey-only helper. Event queues must use mark_rows with event IDs."""
    if queue != JOURNEYS:
        raise ValueError("Use exact event primary keys with mark_rows.")
    ids = [int(str(i).strip()) for i in jrny_ids or [] if str(i).strip().isdigit()]
    with session_scope() as db:
        rows = db.scalars(select(Journey.id).where(
            Journey.service_date == service_date(), Journey.jrny_id.in_(ids),
        )).all()
    return mark_rows(queue, rows, status)


def _london(dt):
    return dt.astimezone(uk_tz).isoformat()


def load_pending(queue):
    """Today's unfinished work, including its exact source primary keys."""
    day = service_date()
    with session_scope() as db:
        if queue == JOURNEYS:
            rows = db.scalars(
                select(Journey).where(
                    Journey.service_date == day,
                    Journey.status.in_([JourneyStatus.PENDING, JourneyStatus.FAILED]),
                )
            ).all()
            data = [
                {
                    "id": j.id,
                    "run": j.run,
                    "jrny_id": j.jrny_id,
                    "name": j.name,
                    "from_address": j.from_address,
                    "to_address": j.to_address,
                    "esc": j.esc or "",
                    "mob": j.mob or "",
                    "notes": j.notes or "",
                    "phone_number": j.phone_number or "",
                    "formatted_time": _london(j.formatted_time),
                    "cost_center": j.cost_center,
                    "status": "",
                }
                for j in rows
            ]
        else:
            types = [EventType.REBOOK] if queue == REBOOKS else list(UPDATE_TYPE.values())
            rows = db.scalars(
                select(JourneyEvent).where(
                    JourneyEvent.service_date == day,
                    JourneyEvent.status == EventStatus.PENDING,
                    JourneyEvent.event_type.in_(types),
                ).order_by(JourneyEvent.id)
            ).all()
            if queue == REBOOKS:
                latest = {}
                revisions = db.scalars(select(JourneyEvent).where(
                    JourneyEvent.service_date == day, JourneyEvent.event_type == EventType.REBOOK,
                ).order_by(JourneyEvent.id)).all()
                for e in revisions:
                    if e.original_booking_id is not None:
                        latest[e.original_booking_id] = e.source_key
                eligible = set(db.execute(select(Journey.cost_center, Journey.jrny_id).where(
                    Journey.service_date == day,
                    Journey.status.not_in([JourneyStatus.CANCELLED, JourneyStatus.ABORTED]),
                )).all())
                confirmed = set(db.scalars(select(Booking.id).where(
                    Booking.service_date == day, Booking.status == BookingStatus.CANCELLED,
                )).all())
                rows = [e for e in rows if e.original_booking_id in confirmed
                        and e.source_key == latest.get(e.original_booking_id)
                        and (e.cost_center, e.jrny_id) in eligible]
            data = [
                {
                    **(e.payload or {}),
                    "id": e.id,
                    "original_booking_id": e.original_booking_id,
                    "source_key": e.source_key,
                    "source_updated_at": e.created_at.isoformat(),
                    "jrny_id": e.jrny_id,
                    "cost_center": e.cost_center,
                    "formatted_time": _london(e.event_time),
                    "type": TYPE_NAME[e.event_type],
                    "status": "",
                }
                for e in rows
            ]
    return pd.DataFrame(data)
