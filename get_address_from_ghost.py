import os
import requests
import json
from pathlib import Path
import sys
import re
from dotenv import load_dotenv
from sqlalchemy import select, update, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from database.pg_models import AddressCache
from database.postgres import session_scope
from database.reference import apply_ghost_name
from send_email import send_mail
from here_routing_v8 import generate_json_from_df
from database.db_conn import JOURNEYS, REBOOKS, mark_jrny_ids_booked, load_pending as load_jobs_to_process

# Ensure dotenv works inside PyInstaller .exe
if getattr(sys, "frozen", False):
    base_path = Path(sys.executable).parent
else:
    base_path = Path(__file__).parent

dotenv_path = base_path / ".env"

load_dotenv(dotenv_path)

AUTOCAB_API_KEY = str(os.getenv("AUTOCAB_API_KEY"))
BASE_URL = "https://autocab-api.azure-api.net/booking/v1/addressFromText"
ADDRESS_LOOKUP_URL = "https://autocab-api.azure-api.net/booking/v1/lookupAddress"
PLACE_ID_URL = "https://autocab-api.azure-api.net/booking/v1/address"

session = requests.Session()
session.headers.update(
    {
        "Content-Type": "application/json",
        "Cache-Control": "no-cache",
        "Ocp-Apim-Subscription-Key": AUTOCAB_API_KEY,
    }
)

# In-memory cache for the lifetime of this Python process.
# Under run_all.py this persists across scheduler cycles.
run_memo: dict[str, dict] = {}


def row_to_result(row):
    return {
        "text": row.text,
        "coordinate": {"latitude": row.lat, "longitude": row.lng},
        "zone": {"id": row.zone_id, "name": row.zone_name},
        "postCode": row.post_code,
        "town": row.town,
    }


def db_lookup(keys):
    """Return (result, set_of_keys_present_in_db) for the given candidate keys."""
    with session_scope() as db:
        rows = db.scalars(select(AddressCache).where(AddressCache.query.in_(keys))).all()
        if not rows:
            return None, set()
        return row_to_result(rows[0]), {r.query for r in rows}


def db_touch(keys):
    if not keys:
        return
    with session_scope() as db:
        db.execute(
            update(AddressCache)
            .where(AddressCache.query.in_(keys))
            .values(last_used=func.current_date())
        )


def db_insert(query, result):
    coord = result.get("coordinate") or {}
    zone = result.get("zone") or {}
    values = dict(
        text=result.get("text", ""),
        lat=coord.get("latitude"),
        lng=coord.get("longitude"),
        zone_id=zone.get("id"),
        zone_name=zone.get("name"),
        post_code=result.get("postCode", ""),
        town=result.get("town", ""),
        last_used=func.current_date(),
    )
    with session_scope() as db:
        db.execute(
            pg_insert(AddressCache)
            .values(query=query, **values)
            .on_conflict_do_update(index_elements=["query"], set_=values)
        )


def normalize_place_payload(p):
    """
    Normalize payloads (from either placeId lookup or fullAddress snapshot)
    into the same shape your code already uses downstream.
    """
    if not isinstance(p, dict):
        return None

    text = p.get("text")
    if not text:
        parts = [p.get("house"), p.get("street"), p.get("town"), p.get("postCode")]
        text = ", ".join([str(x) for x in parts if x])

    coord = p.get("coordinate") or {}
    zone = p.get("zone") or {}

    return {
        "text": text or "",
        "coordinate": {
            "latitude": coord.get("latitude"),
            "longitude": coord.get("longitude"),
        },
        "zone": {
            "id": zone.get("id"),
            "name": zone.get("name"),
        },
        "town": p.get("town") or "",
        "postCode": p.get("postCode") or "",
    }


def fetch_address_by_place_id(place_id: str):
    if not place_id:
        return None

    try:
        r = session.get(PLACE_ID_URL, params={"placeId": place_id}, timeout=10)
    except Exception as e:
        print(f"[WARN] placeId lookup failed: {type(e).__name__}")
        return None

    if r.status_code != 200:
        print(f"[WARN] placeId lookup got HTTP {r.status_code}")
        return None

    return normalize_place_payload(r.json())


def store_address_key(keys, result):
    for k in keys:
        db_insert(k, result)
        run_memo[k] = result


def fetch_address(db_name, query, jrny_id):
    q_original = (query or "").strip()
    if not q_original:
        return None

    q = apply_ghost_name(q_original)
    keys = [q_original] if q == q_original else [q_original, q]

    # within-run memo
    for k in keys:
        if k in run_memo:
            return run_memo[k]

    # SQLite cache
    cached, present = db_lookup(keys)
    if cached:
        db_touch(list(present))
        # backfill any missing alias so future runs hit on either key
        for k in keys:
            if k not in present:
                db_insert(k, cached)
            run_memo[k] = cached
        return cached

    def resolve(data):
        candidates = data if isinstance(data, list) else [data]
        for item in candidates:
            if isinstance(item, dict) and item.get("coordinate"):
                return normalize_place_payload(item)
        for item in candidates:
            if isinstance(item, dict) and item.get("placeID"):
                result = fetch_address_by_place_id(item["placeID"])
                if result:
                    return result
        for item in candidates:
            if isinstance(item, dict) and item.get("fullAddress"):
                return normalize_place_payload(item["fullAddress"])
        return None

    # try addressFromText
    try:
        response = session.get(BASE_URL, params={"text": q}, timeout=10)
        if response.status_code == 200:
            result = resolve(response.json())
            if result:
                store_address_key(keys, result)
                return result
    except Exception as e:
        print(f"[WARN] addressFromText failed: {type(e).__name__}")

    # fallback to lookupAddress
    try:
        response = session.get(ADDRESS_LOOKUP_URL, params={"text": q}, timeout=10)
        if response.status_code == 200:
            result = resolve(response.json())
            if result:
                store_address_key(keys, result)
                return result
    except Exception as e:
        print(f"[WARN] lookupAddress failed: {type(e).__name__}")

    print(f"[WARN] Could not resolve address for journey {jrny_id}")
    mark_jrny_ids_booked(db_name, [jrny_id], status="skipped")

    send_mail(q_original, jrny_id)

    return None


def extract_coordinates(address_json):
    try:
        coord = address_json.get("coordinate", {})
        lat = coord.get("latitude")
        lon = coord.get("longitude")
        if lat is not None and lon is not None:
            return f"{lat}, {lon}"
    except Exception:
        pass
    return ""


def normalize_address(addr):
    if not isinstance(addr, str):
        return ""
    addr = re.sub(
        r"(flat|apt|apartment|room|suite)[^,]*,", "", addr, flags=re.IGNORECASE
    )
    addr = re.sub(r"\s+", " ", addr)
    addr = re.sub(r",\s*", ", ", addr)
    return addr


def parse_coord(s):
    if not isinstance(s, str) or "," not in s:
        return None
    a, b = [x.strip() for x in s.split(",", 1)]
    try:
        return (float(a), float(b))
    except ValueError:
        return None


def process_file(jobs_df, db_name):
    jobs_df = jobs_df.copy()

    # Step 2: Enrich from and to
    jobs_df["g_from"] = None
    jobs_df["g_to"] = None
    jobs_df["from_coord"] = None
    jobs_df["to_coord"] = None
    jobs_df["from_zone_obj"] = None
    jobs_df["to_zone_obj"] = None
    jobs_df["from_town"] = None
    jobs_df["to_town"] = None
    jobs_df["from_post_code"] = None
    jobs_df["to_post_code"] = None
    jobs_df["from_norm"] = jobs_df["from_address"].apply(normalize_address)
    jobs_df["to_norm"] = jobs_df["to_address"].apply(normalize_address)

    for idx, row in jobs_df.iterrows():
        from_place = fetch_address(db_name, row["from_norm"], row.get("jrny_id"))
        to_place = fetch_address(db_name, row["to_norm"], row.get("jrny_id"))
        if from_place:
            jobs_df.at[idx, "g_from"] = from_place.get("text", "")
            jobs_df.at[idx, "from_coord"] = extract_coordinates(from_place)
            jobs_df.at[idx, "from_zone_obj"] = json.dumps(
                from_place.get("zone", {})
            )
            jobs_df.at[idx, "from_town"] = from_place.get("town", "")
            jobs_df.at[idx, "from_post_code"] = from_place.get("postCode", "")

        if to_place:
            jobs_df.at[idx, "g_to"] = to_place.get("text", "")
            jobs_df.at[idx, "to_coord"] = extract_coordinates(to_place)
            jobs_df.at[idx, "to_zone_obj"] = json.dumps(
                to_place.get("zone", {})
            )
            jobs_df.at[idx, "to_town"] = to_place.get("town", "")
            jobs_df.at[idx, "to_post_code"] = to_place.get("postCode", "")


    jobs_df["from_coord_parsed"] = jobs_df["from_coord"].apply(parse_coord)
    jobs_df["to_coord_parsed"] = jobs_df["to_coord"].apply(parse_coord)

    # Route to JSON generator
    generate_json_from_df(jobs_df, db_name)


def main():
    queues = (
        (JOURNEYS, "normal journeys"),
        (REBOOKS, "replacement journeys"),
    )

    for db_model, description in queues:
        jobs_df = load_jobs_to_process(db_model)

        if jobs_df.empty:
            print(f"No pending {description}.")
            continue

        process_file(
            jobs_df,
            db_name=db_model,
        )

if __name__ == "__main__":
    main()
