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
from database.db_conn import UPDATES, load_pending, mark_jrny_ids_booked, service_date
from database.pg_models import Booking
from database.pg_models.enums import BookingStatus
from database.postgres import session_scope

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
    allowed_methods=["GET", "POST", "DELETE"],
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


def update_booking_time(booking_id, new_time, jrny_ids):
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

    try:
        response = session.get(get_url,headers=headers,timeout=10)

        if response.status_code != 200:
            mark_jrny_ids_booked(UPDATES,jrny_ids,"skipped")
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

        update_response = session.post(get_url,headers=headers,json=data,timeout=10)

        success = update_response.status_code in (200, 201)

        mark_jrny_ids_booked(UPDATES,jrny_ids,"updated" if success else "skipped")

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

        mark_jrny_ids_booked(UPDATES,jrny_ids,"skipped")
                          

def process_updates(jobs_to_update_df, booking_log):
    jobs_to_update_df["unique_run"] = "j_id " + jobs_to_update_df["jrny_id"].astype(str)

    booking_map_update = {}
    for ur in jobs_to_update_df["unique_run"].dropna().unique():
        booking_id = get_booking_id_for_jid(ur, booking_log)
        if booking_id is not None:
            booking_map_update[ur] = booking_id

    latest_updates = find_latest_times(jobs_to_update_df, booking_map_update)

    for booking_id, update_info in latest_updates.items():
        if TEST_MODE:
            new_time = shift_time_to_next_year(update_info["new_time"])
        else:
            new_time = update_info["new_time"]

        # Clamp time to now if earlier so job is not updated to a past time which would cause errors
        now_time = pd.to_datetime(new_time)
        if now_time.tzinfo is None:
            now_time = uk_tz.localize(now_time)
        now_uk = datetime.now(uk_tz)
        if now_time < now_uk:
            now_time = now_uk

        update_booking_time(booking_id, now_time.isoformat(), update_info["jrny_ids"])


def find_latest_times(df, booking_map):
    df["formatted_time_dt"] = pd.to_datetime(df["formatted_time"])
    booking_to_runs = defaultdict(list)

    for unique_run, booking_id in booking_map.items():
        booking_to_runs[booking_id].append(unique_run)

    results = {}
    for booking_id, runs in booking_to_runs.items():
        subset = df[df["unique_run"].isin(runs)]
        if subset.empty:
            continue
        latest = subset.loc[subset["formatted_time_dt"].idxmax()]
        jrny_ids = [int(x) for x in subset["jrny_id"].dropna().tolist() if str(x).isdigit()]
        results[booking_id] = {
            "new_time": latest["formatted_time"],
            "unique_runs": runs,
            "jrny_ids": jrny_ids,
        }

    return results


def get_booking_id_for_jid(jid, booking_log):
    """Return the most recently created booking that contains the given j_id.

    booking_log is in creation order (see get_todays_bookings), so the last match is the latest.
    """
    matches = [booking_id for booking_id, jids in booking_log.items() if jid in jids]
    return matches[-1] if matches else None


def mark_booking_cancelled(autocab_booking_id):
    with session_scope() as db:
        db.execute(
            update(Booking)
            .where(
                Booking.autocab_booking_id == int(autocab_booking_id),
                Booking.status == BookingStatus.BOOKED,
            )
            .values(status=BookingStatus.CANCELLED)
        )


def process_cancel_jobs(jobs_to_cancel_df, booking_log):
    # Stop before API requests or database status changes.
    if is_dry_run():
        print("DRY RUN: Autocab booking cancellations prevented.")
        return

    if jobs_to_cancel_df.empty:
        return

    jobs_to_cancel_df = jobs_to_cancel_df.copy()

    jobs_to_cancel_df["unique_run"] = (
        "j_id " + jobs_to_cancel_df["jrny_id"].astype(str)
    )

    # Group journey references by booking to avoid repeated DELETEs.
    booking_to_journeys = defaultdict(set)

    for journey_reference in (
        jobs_to_cancel_df["unique_run"].dropna().unique()
    ):
        booking_id = get_booking_id_for_jid(
            journey_reference,
            booking_log,
        )

        if booking_id is not None:
            booking_to_journeys[booking_id].add(
                journey_reference.removeprefix("j_id ")
            )

    headers = {
        "Cache-Control": "no-cache",
        "Ocp-Apim-Subscription-Key": AUTOCAB_API_KEY,
    }

    for booking_id, jrny_ids in booking_to_journeys.items():
        cancel_url = f"{base_url}{booking_id}"

        try:
            response = session.delete(cancel_url,headers=headers,timeout=10)
        except RequestException:
            # Leave pending when cancellation is not confirmed.
            print(
                "Autocab cancellation request failed; "
                "outcome may be unknown."
            )
            continue

        if response.status_code == 404:
            # Autocab no longer has it: nothing left to cancel, so don't retry forever.
            print("Autocab booking already cancelled.")
        elif response.status_code != 200:
            print(
                "Autocab booking cancellation failed: "
                f"HTTP {response.status_code}."
            )
            continue
        else:
            print("Autocab booking cancellation confirmed.")

        mark_booking_cancelled(booking_id)
        mark_jrny_ids_booked(UPDATES, sorted(jrny_ids), "updated")


def main():
    # Step 1: Reload any booking that need to be processed (not marked as updated/skipped)
    booking_log = get_todays_bookings()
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
    process_updates(jobs_to_update_df, booking_log)
    print(f"Jobs to Cancel:{len(jobs_to_cancel_df)}")
    process_cancel_jobs(jobs_to_cancel_df, booking_log)


if __name__ == "__main__":
    main()