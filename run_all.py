import os
import time
import random
from datetime import datetime, timedelta, time as dtime
from zoneinfo import ZoneInfo  # Python 3.9+

from dotenv import load_dotenv

load_dotenv()

# === Config ===
TZ = ZoneInfo("Europe/London")
OPERATING_START_HOUR = 5
OPERATING_END_HOUR = 21
INTERVAL_MINUTES = 5
# ROLE splits the work: the NWAS site is UK-only, so "scraper" runs on a UK host and
# "worker" (everything else) runs on Railway. "all" runs both, as on the old Windows app.
ROLE = os.getenv("ROLE", "all")
JITTER_MAX_SECONDS = 1.5

def load_tasks():
    """Validate the selected role before importing its dependencies."""
    if ROLE not in {"scraper", "worker", "all"}:
        raise SystemExit(f"ROLE must be scraper, worker or all, not {ROLE!r}")
    required = ["DATABASE_URL"]
    if ROLE in {"scraper", "all"}:
        required += ["NWAS_USERNAME", "NWAS_PASSWORD"]
    if ROLE in {"worker", "all"}:
        required += ["AUTOCAB_API_KEY", "HERE_API_KEY", "CUSTOMER_ID"]
    missing = [name for name in required if not os.getenv(name, "").strip()]
    if missing:
        raise SystemExit("Missing settings: " + ", ".join(missing))
    tasks = []
    if ROLE in {"scraper", "all"}:
        from get_nwas_data import main as run_nwas
        tasks.append(("run_nwas", run_nwas))
    if ROLE in {"worker", "all"}:
        from book_taxis import is_dry_run, recover_stale_bookings
        from get_address_from_ghost import main as run_ghost
        from update_booking_time import main as update_booking_time
        is_dry_run()  # Reject malformed flags before the scheduler starts.
        tasks += [("recover_stale_bookings", recover_stale_bookings),
                  ("update_booking_time", update_booking_time), ("run_ghost", run_ghost)]
    return tasks


# === Time helpers ===
def now() -> datetime:
    return datetime.now(TZ)


def within_operating_hours(dt: datetime) -> bool:
    start = dt.replace(hour=OPERATING_START_HOUR, minute=0, second=0, microsecond=0)
    end = dt.replace(hour=OPERATING_END_HOUR, minute=0, second=0, microsecond=0)
    return start <= dt < end


def seconds_until_next_start(dt: datetime) -> float:
    if within_operating_hours(dt):
        return 0.0
    start_today = dt.replace(
        hour=OPERATING_START_HOUR, minute=0, second=0, microsecond=0
    )
    if dt < start_today:
        target = start_today
    else:
        target_date = (dt + timedelta(days=1)).date()
        target = datetime.combine(target_date, dtime(hour=OPERATING_START_HOUR), TZ)
    return max(0.0, (target - dt).total_seconds())


def seconds_until_end(dt: datetime) -> float:
    end = dt.replace(hour=OPERATING_END_HOUR, minute=0, second=0, microsecond=0)
    return max(0.0, (end - dt).total_seconds())


def capped_sleep(seconds: float) -> None:
    jitter = random.uniform(0, JITTER_MAX_SECONDS) if seconds > 0 else 0.0
    time.sleep(max(0.0, seconds) + jitter)


# === Main loop ===
def main() -> None:
    tasks = load_tasks()
    interval_seconds = INTERVAL_MINUTES * 60

    try:
        while True:
            t = now()

            # If outside hours, sleep to the next start
            wait = seconds_until_next_start(t)
            if wait > 0:
                print(f"Outside operating hours (5am–9pm). Sleeping until {now() + timedelta(seconds=wait)}")
                capped_sleep(wait)
                continue

            for name, fn in tasks:
                try:
                    fn()
                except SystemExit as e:  # don't let sys.exit kill the scheduler
                    print(f"{name} exited with code {getattr(e, 'code', None)}; continuing scheduler")
                except Exception as e:
                    print(f"{name} failed: {type(e).__name__}")

            remaining_today = seconds_until_end(now())
            sleep_for = min(interval_seconds, remaining_today) if remaining_today > 0 else 0
            if sleep_for == 0:
                continue
            capped_sleep(sleep_for)

    except KeyboardInterrupt:
        print("Stopped by user.")


if __name__ == "__main__":
    main()
