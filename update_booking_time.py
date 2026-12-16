import os
import pandas as pd
import requests
from datetime import datetime, timedelta
from book_taxis import is_dry_run
from pytz import timezone
from dateutil.parser import isoparse
from collections import defaultdict
from requests.exceptions import RequestException
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from sqlalchemy import select, update
from database.db_conn import UPDATES, load_pending, mark_rows, matching_bookings, service_date
from database.pg_models import Booking, JourneyEvent
from database.pg_models.enums import BookingStatus, EventType, EventStatus
from database.postgres import session_scope
from send_email import send_alert

# Constants
uk_tz = timezone("Europe/London")
base_url = "https://autocab-api.azure-api.net/booking/v1/booking/"
session = requests.Session()
AUTOCAB_API_KEY = os.getenv("AUTOCAB_API_KEY")
TEST_MODE = os.getenv("TEST_MODE", "False").lower() in ("true", "1", "yes")

retry = Retry(
    total=2,
    backoff_factor=0.4,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["GET"],
    raise_on_status=False,
)

adapter = HTTPAdapter(max_retries=retry)
session.mount("https://", adapter)


def shift_time_to_next_year(iso_datetime_str):
    dt = isoparse(iso_datetime_str)
    try:
        return dt.replace(year=dt.year + 1).isoformat()
    except ValueError:
        return (dt + timedelta(days=365)).isoformat()


def get_todays_bookings():
    """Today's live bookings, oldest first, as {autocab_booking_id: ["j_id N", ...]}."""
    with session_scope() as db:
        rows = db.execute(
            select(Booking.autocab_booking_id, Booking.jrny_ids).where(
                Booking.service_date == service_date(),
                Booking.status == BookingStatus.BOOKED,
            ).order_by(Booking.id)
        ).all()
    return {str(b): [f"j_id {j}" for j in ids] for b, ids in rows}


def update_booking_time(booking_id, new_time, jrny_ids, event_ids=()):
    # Stop before API requests or database status changes.
    if is_dry_run():
        print("DRY RUN: Autocab booking update prevented.")
        return

    get_url = f"{base_url}{booking_id}"

    headers = {
        "Cache-Control": "no-cache",
        "Ocp-Apim-Subscription-Key": AUTOCAB_API_KEY,
    }

    nt = pd.to_datetime(new_time)

    if nt.tzinfo is None:
        nt = uk_tz.localize(nt)

    payload_time = nt.isoformat()
    payload_time_utc = nt.astimezone(timezone("UTC")).isoformat()

    submitted = False
    try:
        response = session.get(get_url,headers=headers,timeout=10)

        if response.status_code != 200:
            print(
                "Failed to fetch Autocab booking details: "
                f"HTTP {response.status_code}."
            )
            return

        data = response.json()

        if not isinstance(data, dict):
            print("Autocab returned an unexpected booking response.")
            return

        # Preserve existing behaviour: remove capability 35,
        # retaining wheelchair capability 38 when present.
        capabilities = data.get("capabilities") or []
        data["capabilities"] = [
            capability
            for capability in capabilities
            if capability != 35
        ]

        data["pickupDueTime"] = payload_time
        data["pickupDueTimeUtc"] = payload_time_utc

        submitted = True
        update_response = session.post(get_url,headers=headers,json=data,timeout=10)

        success = update_response.status_code in (200, 201)

        if success:
            mark_rows(UPDATES, event_ids, "updated")
        elif update_response.status_code >= 500 or update_response.status_code == 408:
            hold_events(event_ids, "time_update_unknown")

        if success:
            print("Autocab booking time updated.")
        else:
            print(
                "Autocab booking update failed: "
                f"HTTP {update_response.status_code}."
            )

    except Exception:
        # Avoid printing patient data or request details.
        print("Autocab booking update failed; outcome may be unknown.")

        if submitted:
            hold_events(event_ids, "time_update_unknown")
                          

def hold_events(event_ids, reason):
    if is_dry_run():
        return
    mark_rows(UPDATES, event_ids, "held")
    send_alert("Booking update held", f"Events {', '.join(map(str, event_ids))}: {reason}. Check Autocab before resolving these events.")


def process_updates(jobs_to_update_df, booking_log=None):
    if jobs_to_update_df.empty:
        return
    groups = defaultdict(list)
    with session_scope() as db:
        for row in jobs_to_update_df.to_dict("records"):
            matches = matching_bookings(db, service_date(), row["cost_center"], [int(row["jrny_id"])])
            if len(matches) == 1 and matches[0].status == BookingStatus.BOOKED and matches[0].cost_center == row["cost_center"]:
                groups[str(matches[0].autocab_booking_id)].append(row)
            elif matches:
                hold_events([row["id"]], "booking_outcome_or_membership_unknown")
    for booking_id, rows in groups.items():
        info = find_latest_times(pd.DataFrame(rows), {"all": booking_id})[booking_id]
        new_time = shift_time_to_next_year(info["new_time"]) if TEST_MODE else info["new_time"]
        nt = pd.to_datetime(new_time)
        if nt.tzinfo is None:
            nt = uk_tz.localize(nt)
        nt = max(nt, datetime.now(uk_tz))
        update_booking_time(booking_id, nt.isoformat(), info["jrny_ids"], info["event_ids"])


def find_latest_times(df, booking_map):
    """Use source observation order, including changes to an earlier clock time."""
    results = {}
    for booking_id in set(booking_map.values()):
        subset = df
        if "unique_run" in df.columns:
            runs = [run for run, bid in booking_map.items() if bid == booking_id]
            subset = df[df["unique_run"].isin(runs)]
        if subset.empty:
            continue
        latest = subset.sort_values("id").iloc[-1]
        results[booking_id] = {
            "new_time": latest["formatted_time"],
            "jrny_ids": list(subset["jrny_id"].astype(int)),
            "event_ids": list(subset["id"].astype(int)),
        }
    return results


def get_booking_id_for_jid(jid, booking_log):
    """Return the most recently created booking that contains the given j_id.

    booking_log is in creation order (see get_todays_bookings), so the last match is the latest.
    """
    matches = [booking_id for booking_id, jids in booking_log.items() if jid in jids]
    return matches[-1] if matches else None


def mark_booking_cancelled(row_id, event_ids):
    """Commit confirmation of the specific original and its cancellation events."""
    with session_scope() as db:
        db.execute(update(Booking).where(
            Booking.id == row_id, Booking.service_date == service_date(), Booking.status == BookingStatus.BOOKED,
        ).values(status=BookingStatus.CANCELLED, last_error=None))
        db.execute(update(JourneyEvent).where(
            JourneyEvent.id.in_(event_ids), JourneyEvent.service_date == service_date(),
            JourneyEvent.original_booking_id == row_id,
            JourneyEvent.event_type.in_([EventType.CANCELLED, EventType.ABORTED]),
        ).values(status=EventStatus.DONE))


def process_cancel_jobs(jobs_to_cancel_df, booking_log=None):
    if is_dry_run():
        print("DRY RUN: Autocab booking cancellations prevented.")
        return
    if jobs_to_cancel_df.empty:
        return
    groups = defaultdict(list)
    for event in jobs_to_cancel_df.to_dict("records"):
        event_id = int(event["id"])
        with session_scope() as db:
            bound = event.get("original_booking_id")
            original = db.get(Booking, int(bound)) if pd.notna(bound) else None
            if original is None:
                matches = matching_bookings(db, service_date(), event["cost_center"], [int(event["jrny_id"])])
                if not matches:
                    # No active or ambiguous create exists, and ingestion has
                    # already excluded the cancelled journey from new claims.
                    mark_rows(UPDATES, [event_id], "updated")
                    continue
                if len(matches) != 1:
                    hold_events([event_id], "ambiguous_original_booking")
                    continue
                original = matches[0]
            if original.service_date != service_date() or original.cost_center != event["cost_center"] or not original.jrny_ids:
                hold_events([event_id], "original_membership_unknown")
                continue
            if original.status == BookingStatus.CANCELLED:
                mark_rows(UPDATES, [event_id], "updated")
                continue
            if original.status != BookingStatus.BOOKED or not original.autocab_booking_id:
                hold_events([event_id], "create_outcome_unknown")
                continue
            db.execute(update(JourneyEvent).where(JourneyEvent.id == event_id)
                       .values(original_booking_id=original.id))
            groups[(original.id, original.autocab_booking_id)].append(event_id)
    headers = {"Cache-Control": "no-cache", "Ocp-Apim-Subscription-Key": AUTOCAB_API_KEY}
    for (row_id, autocab_id), event_ids in groups.items():
        try:
            response = session.delete(f"{base_url}{autocab_id}", headers=headers, timeout=10)
        except RequestException:
            hold_events(event_ids, "cancellation_outcome_unknown")
            continue
        if response.status_code == 200:
            mark_booking_cancelled(row_id, event_ids)
            print("Autocab booking cancellation confirmed.")
        elif response.status_code in (404, 408):
            # A missing booking is not proof that this specific booking was
            # cancelled. The operator can confirm with resolve_booking.py.
            hold_events(event_ids, f"cancellation_http_{response.status_code}")
        else:
            print(f"Autocab cancellation failed: HTTP {response.status_code}; remains pending.")


def main():
    # Step 1: Reload any booking that need to be processed (not marked as updated/skipped)
    combined_df = load_pending(UPDATES)

    if combined_df.empty:
        print("No jobs to update or cancel.")
        return

    # Step 2: proceed with normal update/cancel
    # Create 2 dataframes, this is for jobs that need to update
    jobs_to_update_df = combined_df[
        (combined_df["type"] == "R") & (combined_df["status"] != "updated")
    ].copy()

    # This is the dataframe for jobs that need to be cancelled
    jobs_to_cancel_df = combined_df[
        (combined_df["type"].isin(["ABORTED", "CANCELLED"]))
        & (combined_df["status"] != "updated")
    ].copy()


    print(f"Jobs to Update:{len(jobs_to_update_df)}")
    print(f"Jobs to Cancel:{len(jobs_to_cancel_df)}")
    process_cancel_jobs(jobs_to_cancel_df)
    process_updates(jobs_to_update_df)


if __name__ == "__main__":
    main()