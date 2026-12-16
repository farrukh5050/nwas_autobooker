import pandas as pd
import re
from datetime import datetime
import pytz
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult
from database.postgres import session_scope
from database.pg_models import Journey, JourneyEvent, JourneyStatus
from database.pg_models.enums import EventStatus, EventType
from typing import cast

JRNY_ID_COLUMN = "jrny id"
UNWANTED_TEXT = ">>>>>"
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
    value = str(row.get(key, "") or "")
    return value[:limit] if limit else value


def _ts(value):
    """ISO string -> aware datetime, or None if unreadable."""
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return uk_tz.localize(dt) if dt.tzinfo is None else dt


def save_to_db(df: pd.DataFrame,) -> int:
    """
    Save logsheet rows to DB grouped by cost_center.
    - Dedupes per cost_center on (jrny_id, formatted_time)
    """
    if df is None or df.empty:
        return 0

    df = df.copy()
    df.columns = df.columns.str.strip().str.lower()
    df = df[~df.apply(lambda row: row.astype(str).str.contains(UNWANTED_TEXT, case=False).any(), axis=1)]

    # Ensure formatted_time
    if "formatted_time" not in df.columns and "time" in df.columns:
        df["formatted_time"] = df["time"].apply(extract_departure_time)

    # Normalise keys
    df[JRNY_ID_COLUMN] = df[JRNY_ID_COLUMN].astype(str).str.strip()
    df["formatted_time"] = df["formatted_time"].astype(str).str.strip()
    df["cost_center"] = df["cost_center"].astype(str).str.strip()

    inserted = 0

    with session_scope() as db:
        # Group cost centers and insert rows
        for cost_center, group in df.groupby("cost_center"):
            group = group.iloc[1:].reset_index(drop=True)

            # Ensure status exists
            if "status" not in group.columns:
                group["status"] = ""

            # Formatted_time cleanup
            group["formatted_time"] = group["formatted_time"].str.replace(
                r"\s*R:00\s*", "", regex=True
            )
            group["formatted_time"] = group["formatted_time"].astype(str).str.extract(r"^(\S+)")

            # Insert rows for this cost_center
            for _, row in group.iterrows():
                jrny = str(row.get(JRNY_ID_COLUMN, "")).strip()
                ftime = str(row.get("formatted_time", "")).strip()

                jrny_id = int(jrny)
                when = _ts(ftime)
                if when is None:
                    print(f"Skipping journey {jrny_id}: unreadable time.")
                    continue

                result = db.execute(
                    pg_insert(Journey)
                    .values(
                        service_date=service_date(),
                        jrny_id=jrny_id,
                        cost_center=str(cost_center),
                        run=_s(row, "run", 100),
                        name=_s(row, "name", 255),
                        from_address=_s(row, "from"),
                        to_address=_s(row, "to"),
                        esc=_s(row, "esc", 50),
                        mob=_s(row, "mob", 20),
                        notes=_s(row, "notes"),
                        phone_number=_s(row, "phone no", 50),
                        formatted_time=when,
                    )
                    .on_conflict_do_nothing(constraint="uq_journey_service_date")
                    .returning(Journey.id)
                )
                inserted += len(result.all())  # rowcount is -1 for ON CONFLICT
        return inserted
    

def save_updates_to_db(df: pd.DataFrame) -> int:
    """
    Extract update rows (CANCELLED/ABORTED + R-times) and store them in UpdateLogsheet.
    Dedupes per cost_center on (jrny_id, formatted_time).
    Returns number of rows inserted.
    """
    if df is None or df.empty:
        return 0

    df = df.copy()
    df.columns = df.columns.str.strip().str.lower()

    # Fill down run column
    if "run" in df.columns:
        df["run"] = df["run"].where(df["run"].astype(str).str.contains("Run", na=False)).ffill()

    # Build matched_rows (same logic as save_update_excel)
    matched_rows = []

    inserted = 0

    # Step 1: CANCELLED / ABORTED detected in the *next row* after a jrny id row
    for i in range(len(df) - 1):
        current_row = df.iloc[i]
        next_row = df.iloc[i + 1]

        jrny_id = str(current_row.get(JRNY_ID_COLUMN, "")).strip()
        next_jrny_id = str(next_row.get(JRNY_ID_COLUMN, "")).lower()

        if jrny_id.isdigit():
            if "cancelled" in next_jrny_id:
                row_type = "CANCELLED"
            elif "aborted" in next_jrny_id:
                row_type = "ABORTED"
            else:
                continue

            full_row = current_row.copy()
            full_row["type"] = row_type
            full_row["formatted_time"] = format_time_string(current_row.get("time", ""))
            matched_rows.append(full_row)

    # Step 2: R-times
    for _, row in df.iterrows():
        jrny_id = str(row.get(JRNY_ID_COLUMN, "")).strip()
        time_val = str(row.get("time", "")).lower()

        if jrny_id.isdigit() and "r" in time_val:
            full_row = row.copy()
            full_row["type"] = "R"
            full_row["formatted_time"] = format_time_string(row.get("time", ""))
            matched_rows.append(full_row)

    updates_df = pd.DataFrame(matched_rows)
    if updates_df.empty or "cost_center" not in updates_df.columns:
        return 0

    # Normalize keys
    updates_df[JRNY_ID_COLUMN] = updates_df[JRNY_ID_COLUMN].astype(str).str.strip()
    updates_df["formatted_time"] = updates_df["formatted_time"].astype(str).str.strip()
    updates_df["cost_center"] = updates_df["cost_center"].astype(str).str.strip()

    with session_scope() as db:
        for cost_center, group in updates_df.groupby("cost_center"):
            # formatted_time cleanup (match your other save funcs)
            group["formatted_time"] = group["formatted_time"].str.replace(
                r"\s*R:00\s*", "", regex=True
            )
            group["formatted_time"] = group["formatted_time"].astype(str).str.extract(r"^(\S+)")

            for _, row in group.iterrows():
                jrny = str(row.get(JRNY_ID_COLUMN, "")).strip()
                ftime = str(row.get("formatted_time", "")).strip()
                if not jrny.isdigit() or not ftime:
                    continue

                when = _ts(ftime)
                if when is None:
                    continue

                result = db.execute(
                    pg_insert(JourneyEvent)
                    .values(
                        service_date=service_date(),
                        cost_center=str(cost_center),
                        jrny_id=int(jrny),
                        event_type=UPDATE_TYPE[str(row.get("type"))],
                        event_time=when,
                    )
                    .on_conflict_do_nothing(constraint="uq_journey_event")
                    .returning(JourneyEvent.id)
                )
                inserted += len(result.all())  # rowcount is -1 for ON CONFLICT

        return inserted


def save_rebooks_to_db(df: pd.DataFrame) -> int:
    if df is None or df.empty:
        return 0

    df = df.copy()
    df.columns = df.columns.str.strip().str.lower()

    # Clean + fill Run
    df.loc[:, RUN_COLUMN] = df[RUN_COLUMN].replace(r"(?i)^ack$", "", regex=True)
    df.loc[:, RUN_COLUMN] = df[RUN_COLUMN].mask(
        df[RUN_COLUMN].astype("string").str.fullmatch(r"\s*", na=False), pd.NA
    )
    df.loc[:, RUN_COLUMN] = df[RUN_COLUMN].where(
        df[RUN_COLUMN].astype(str).str.contains("Run", na=False)
    ).ffill()

    # Keep >>>>> rows, they contain CANCELLED / ABORTED markers
    df[JRNY_ID_COLUMN] = df[JRNY_ID_COLUMN].astype(str).str.strip()

    if "cost_center" not in df.columns:
        df["cost_center"] = (
            df[JRNY_ID_COLUMN]
            .str.extract(r"((?:STC|SPH)[A-Z0-9]+)", expand=False)
            .ffill()
            .astype("string")
        )

    inserted = 0

    with session_scope() as db:
        for (cost_center, run_name), group in df.groupby(["cost_center", RUN_COLUMN], dropna=False):
            group = group.reset_index(drop=True)

            # Valid journey rows are numeric jrny ids
            is_journey = group[JRNY_ID_COLUMN].astype(str).str.strip().str.isdigit()

            # Look at the next row text to detect CANCELLED / ABORTED
            next_text = group.shift(-1).fillna("").astype(str).agg(" ".join, axis=1)

            # A cancelled journey is a numeric journey row whose next row contains the marker
            journey_is_cancelled = is_journey & next_text.str.contains(
                r"\b(?:cancelled|aborted)\b",
                case=False,
                na=False,
                regex=True,
            )

            # Only runs with at least one cancelled/aborted journey are relevant
            if not journey_is_cancelled.any():
                continue

            # Keep the OTHER valid journeys in that run
            keep = group[is_journey & ~journey_is_cancelled].copy()
            if keep.empty:
                continue

            # Pull phone from the next row text
            keep[PHONE_COLUMN] = next_text.loc[keep.index].apply(extract_phone_numbers)

            # Build formatted_time
            if "time" not in keep.columns:
                continue
            keep["formatted_time"] = keep["time"].apply(format_time_string)

            for _, row in keep.iterrows():
                jrny = str(row.get(JRNY_ID_COLUMN, "")).strip()
                ftime = str(row.get("formatted_time", "")).strip()

                if not jrny.isdigit() or not ftime:
                    continue

                when = _ts(ftime)
                if when is None:
                    continue

                payload = {
                    "run": str(run_name or ""),
                    "name": _s(row, "name"),
                    "from_address": _s(row, "from"),
                    "to_address": _s(row, "to"),
                    "esc": _s(row, "esc"),
                    "mob": _s(row, "mob"),
                    "notes": _s(row, "notes"),
                    "phone_number": _s(row, PHONE_COLUMN),
                }
                result = db.execute(
                    pg_insert(JourneyEvent)
                    .values(
                        service_date=service_date(),
                        cost_center=str(cost_center),
                        jrny_id=int(jrny),
                        event_type=EventType.REBOOK,
                        event_time=when,
                        payload=payload,
                    )
                    .on_conflict_do_nothing(constraint="uq_journey_event")
                    .returning(JourneyEvent.id)
                )
                inserted += len(result.all())  # rowcount is -1 for ON CONFLICT

    return inserted


def mark_jrny_ids_booked(queue, jrny_ids, status):
    """Set status on today's rows of a queue (JOURNEYS, REBOOKS or UPDATES)."""
    cleaned = []
    for x in jrny_ids or []:
        try:
            cleaned.append(int(str(x).strip()))
        except Exception:
            pass
    if not cleaned:
        return 0

    day = service_date()
    if queue == JOURNEYS:
        stmt = (
            update(Journey)
            .where(Journey.service_date == day, Journey.jrny_id.in_(cleaned))
            .values(status=JOURNEY_STATUS[status])
        )
    else:
        types = [EventType.REBOOK] if queue == REBOOKS else list(UPDATE_TYPE.values())
        stmt = (
            update(JourneyEvent)
            .where(
                JourneyEvent.service_date == day,
                JourneyEvent.jrny_id.in_(cleaned),
                JourneyEvent.event_type.in_(types),
            )
            .values(status=EVENT_STATUS[status])
        )

    try:
        with session_scope() as session:
            return cast(CursorResult, session.execute(stmt)).rowcount
    except Exception as e:
        print(f"[DB ERROR] Failed updating {queue}: {type(e).__name__}")
        return 0


def _london(dt):
    return dt.astimezone(uk_tz).isoformat()


def load_pending(queue):
    """Today's unfinished work, shaped like the old SQLite tables."""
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
                )
            ).all()
            data = [
                {
                    **(e.payload or {}),
                    "id": e.id,
                    "jrny_id": e.jrny_id,
                    "cost_center": e.cost_center,
                    "formatted_time": _london(e.event_time),
                    "type": TYPE_NAME[e.event_type],
                    "status": "",
                }
                for e in rows
            ]
    return pd.DataFrame(data)
