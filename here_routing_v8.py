import os
import requests
import pandas as pd
import json
from datetime import datetime, timedelta
from geopy.distance import geodesic
import re
from book_taxis import (is_dry_run, make_booking, parse_int_list,
                        FORBIDDEN_DRIVERS, REQUESTED_DRIVERS, FORBIDDEN_VEHICLES, REQUESTED_VEHICLES)
from send_email import send_alert
from database.db_conn import REBOOKS, mark_rows
from database.reference import apply_ghost_name, get_time_adjustment
from dotenv import load_dotenv
import html

load_dotenv()

HERE_API_KEY = os.getenv("HERE_API_KEY")
API_URL = "https://wps.hereapi.com/v8/findsequence2"
TEST_MODE = os.getenv("TEST_MODE", "False").lower() in ("true", "1", "yes")
COMPANY_ID = int(os.getenv("COMPANY_ID", "1"))
CUSTOMER_ID=os.getenv("CUSTOMER_ID")

CAPABILITIES = parse_int_list(os.getenv("CAPABILITIES"))

POSTCODE_RE = re.compile(
    r"""
    ^[A-Z]{1,2}\d{1,2}[A-Z]?\s*\d[A-Z]{2}$   # loose UK postcode matcher (e.g. M40 1LQ, OL2 6JG)
""",
    re.IGNORECASE | re.VERBOSE,
)


def shift_datetime_one_year(value):
    try:
        return value.replace(year=value.year + 1)
    except ValueError:
        return value.replace(month=2, day=28, year=value.year + 1)


def trim_address_text(text, town="", post_code=""):
    if not text:
        return ""

    trimmed_text = str(text).strip()
    parts = [part.strip() for part in trimmed_text.split(",")]

    while parts and post_code and parts[-1].lower() == str(post_code).strip().lower():
        parts.pop()

    while parts and town and parts[-1].lower() == str(town).strip().lower():
        parts.pop()

    if not parts:
        return ""

    return ", ".join(parts)


def decode_zone(zone_obj):
    if isinstance(zone_obj, str):
        try:
            return json.loads(zone_obj)
        except:
            return {}
    return zone_obj if isinstance(zone_obj, dict) else {}


def coord_tuple(coord_str):
    try:
        if pd.isna(coord_str):
            return None
        coord_str = str(coord_str).replace("(", "").replace(")", "").strip()
        coord_str = re.sub(r"\s+", " ", coord_str)
        if "," not in coord_str and " " in coord_str:
            coord_str = coord_str.replace(" ", ",")
        parts = coord_str.split(",")
        if len(parts) != 2:
            return None
        return tuple(map(float, parts))
    except:
        return None


def is_hospital(address):
    address_lower = address.lower()
    keywords = [
        "hexagon",
        "christie",
        "salford royal",
        "hospital",
        "infirmary",
        "dialysis",
        "royal manchester",
        "ladywell building",
        "north west heart centre",
        "mft",
        "north manchester community diagnostic centre",
        "turnberg building",
        "irving building",
        "octagon house",
        "radcliffe primary care",
        "rochdale infirmary",
        "manchester royal infirmary",
    ]
    return any(k in address_lower for k in keywords)


def extract_middle_note(address):
    if not isinstance(address, str):
        return ""

    # split and clean empty chunks
    parts = [p.strip() for p in address.split(",") if p.strip()]
    if not parts:
        return ""

    flat_keywords = ("flat", "apartment", "apt", "unit", "suite")

    # helper: check if a string is just a number (optionally with a letter suffix)
    def is_bare_number(s: str) -> bool:
        return bool(re.fullmatch(r"\d+[A-Za-z]?", s.strip()))

    # 1) Prefer flat/apartment-style chunk (+ next segment if sensible)
    for i, part in enumerate(parts):
        if any(k in part.lower() for k in flat_keywords):
            note_parts = [part]
            if i + 1 < len(parts) and not POSTCODE_RE.match(
                parts[i + 1].replace(" ", "")
            ):
                note_parts.append(parts[i + 1])
            return ", ".join(note_parts)

    # 2) Fallbacks (but skip bare numbers)
    if POSTCODE_RE.match(parts[0].replace(" ", "")) and len(parts) >= 3:
        if not is_bare_number(parts[1]):
            return parts[1]

    if len(parts) == 3 and not is_bare_number(parts[1]):
        return parts[1]

    return ""


def clean_note(note: str) -> str:
    if not isinstance(note, str):
        return ""
    note = html.unescape(note)
    note = re.sub(r"[#&;]", "", note)  # remove special chars
    note = re.sub(r"\s+", " ", note)  # collapse whitespace
    return note.strip()


def normalize_phone(phone):
    if isinstance(phone, (float, int)):
        s = str(int(phone))
    else:
        s = str(phone).strip()
    # if it's numeric, normalise to 11 digits like before
    return s.zfill(11) if s.isdigit() and len(s) <= 11 else s


def build_metadata(passengers):
    names = " + ".join(
        [p.get("name", "").strip() for p in passengers if pd.notna(p.get("name"))]
    )
    has_escort = any(
        "R=1" in str(p.get("esc", "")) or "M=1" in str(p.get("esc", ""))
        for p in passengers
    )
    if has_escort:
        names += " + 1"

    # collect ALL phone numbers
    raw_phones = [p.get("phone_number") for p in passengers if pd.notna(p.get("phone_number"))]
    phones = [normalize_phone(p) for p in raw_phones]

    primary_phone = phones[0] if phones else ""
    extra_phones = phones[1:] if len(phones) > 1 else []


    job_note = "; ".join(
    clean_note(p.get("notes"))
    for p in passengers
        if p.get("notes") 
        and str(p.get("notes")).strip().lower() != "nan")

    if not job_note:
        job_note = "Please go inside"

    refs = " + ".join(
        [str(int(p.get("jrny_id"))) for p in passengers if pd.notna(p.get("jrny_id"))]
    )

    # now we return extra_phones as well
    return names, primary_phone, job_note, refs, extra_phones

def has_w1_mobility(passengers) -> bool:
    """Return whether a booking group contains W1 or EW1 mobility."""
    return any(
        passenger.get("mob") in ("W1", "EW1")
        for passenger in passengers
    )


def adjust_pickup_time(passengers,pickup_is_hospital,destination_is_hospital,pickup_coord,dest_coord,pickup_text,*,has_w1: bool,shift_year=False):
    passenger_times = [
        (passenger, pd.to_datetime(passenger.get("formatted_time")))
        for passenger in passengers
        if pd.notna(passenger.get("formatted_time"))
    ]

    times = [
        passenger_time
        for passenger, passenger_time in passenger_times
        if not pickup_is_hospital
        or apply_ghost_name(
            str(passenger.get("from_address", ""))
        ) == pickup_text
    ]

    if not times:
        return None

    base_time = min(times)

    if shift_year:
        base_time = shift_datetime_one_year(base_time)

    if pickup_is_hospital and destination_is_hospital:
        base_time -= timedelta(minutes=45)

    elif not pickup_is_hospital:
        distance = (
            geodesic(pickup_coord, dest_coord).miles
            if pickup_coord and dest_coord
            else 0
        )

        base_time -= timedelta(
            minutes=60 if distance > 10 else 45
        )

    # Use the mobility result already calculated for this group.
    if has_w1:
        base_time -= timedelta(minutes=40)

    for passenger in passengers:
        passenger_name = str(
            passenger.get("name", "")
        ).strip()

        from_address = str(
            passenger.get("from_address", "")
        ).strip().lower()

        adjustment = get_time_adjustment(passenger_name)

        if adjustment:
            mapped_address, minutes = adjustment

            if (
                str(mapped_address).strip().lower()
                == from_address
            ):
                base_time += timedelta(minutes=minutes)
                break

    return base_time.isoformat()

def find_optimal_route_from_coords(run_df):
    waypoints, seen = [], set()
    for idx, passenger in run_df.iterrows():
        for label, direction in (("pickup", "from"), ("drop", "to")):
            coord = coord_tuple(passenger.get(f"{direction}_coord"))
            address = passenger.get(f"{direction}_norm")
            if not coord or not address:
                raise ValueError("incomplete_route_input")
            key = (label, address.lower().strip(), coord)
            if key in seen:
                continue
            seen.add(key)
            waypoints.append({
                "id": f"wp{len(waypoints)}", "label": label, "type": label,
                "coord": coord, "original": address,
                "coordinate": {"latitude": coord[0], "longitude": coord[1]},
                "zone": passenger.get(f"{direction}_zone_obj", {}),
                "town": passenger.get(f"{direction}_town", ""),
                "row_index": idx, "direction": direction,
            })
    pickups = [p for p in waypoints if p["label"] == "pickup"]
    drops = [p for p in waypoints if p["label"] == "drop"]
    if not pickups or not drops:
        raise ValueError("incomplete_route_input")
    if len(pickups) == len(drops) == 1:
        return pickups + drops
    start = max(pickups, key=lambda p: max(geodesic(p["coord"], d["coord"]).miles for d in drops))
    end = max(drops, key=lambda d: max(geodesic(d["coord"], p["coord"]).miles for p in pickups))
    intermediate = [p for p in waypoints if p["id"] not in (start["id"], end["id"])]
    api_key = os.getenv("HERE_API_KEY")
    if not api_key:
        raise ValueError("Missing HERE_API_KEY")

    def parameter(point):
        return f"{point['id']};{point['coord'][0]},{point['coord'][1]}"

    params = {"apikey": api_key, "mode": "fastest;car;traffic:disabled",
              "start": parameter(start), "end": parameter(end), "improveFor": "time"}
    params.update({f"destination{i}": parameter(p) for i, p in enumerate(intermediate, 1)})
    response = requests.get(API_URL, params=params, timeout=10)
    if response.status_code != 200:
        raise ValueError(f"HERE_HTTP_{response.status_code}")
    data = response.json()
    results = data.get("results", []) if isinstance(data, dict) else []
    sequence = results[0].get("waypoints", []) if results else []
    by_id = {p["id"]: p for p in waypoints}
    received = [step.get("id") for step in sequence]
    if len(received) != len(by_id) or set(received) != set(by_id):
        raise ValueError("incomplete_route_response")
    ordered = [by_id[pid] for pid in received]
    # Preserve the existing rule: all pickups precede all drop-offs.
    return [p for p in ordered if p["label"] == "pickup"] + [p for p in ordered if p["label"] == "drop"]


def classify_run_addresses_with_corrected_vias(run_df):
    points = find_optimal_route_from_coords(run_df)
    if len(points) < 2:
        raise ValueError("incomplete_route")

    # First pickup
    pickup = next((p for p in points if p["type"] == "pickup"), None)
    # Last drop
    destination = next((p for p in reversed(points) if p["type"] == "drop"), None)

    # All other points become vias (even if they are pickups or drops)
    vias = [p for p in points if p not in (pickup, destination)]

    def format_point(p):
        zone = decode_zone(p["zone"])
        return {
            "_row_index": p["row_index"],
            "_direction": p["direction"],
            "address": {
                "text": p["original"],
                "zone": zone,
                "zoneId": zone.get("id", 0),
                "coordinate": p["coordinate"],
                "town": p["town"],
            }
        }

    return {
        "pickup": format_point(pickup),
        "destination": format_point(destination),
        "vias": [
            {"type": "Via", **format_point(via), "note": ""}
            for via in vias
        ],
    }


def build_office_note(passengers, extra_phones, appt_time, pickup_is_hospital):
    # Build named extra phones from passengers, skipping the first phone-bearing passenger
    phone_bearing_passengers = []
    for p in passengers:
        phone = p.get("phone_number")
        if pd.notna(phone) and str(phone).strip():
            phone_bearing_passengers.append((str(p.get("name", "")), normalize_phone(phone)))

    named_extras = [
        f"{name}: {phone}"
        for name, phone in phone_bearing_passengers[1:]  # skip primary
        if phone
    ]

    # Fallback: if passenger phone mapping failed but extra_phones exists, use raw extras
    if not named_extras and extra_phones:
        named_extras = [normalize_phone(phone) for phone in extra_phones if str(phone).strip()]

    if pickup_is_hospital:
        return " | ".join(named_extras) if named_extras else f"APPT Time {appt_time}"

    parts = [f"APPT Time {appt_time}"]
    if named_extras:
        parts.extend(named_extras)

    return " | ".join(parts)


def get_capabilities(pickup_is_hospital: bool,destination_is_hospital: bool,*,has_w1: bool):
    """Build capabilities using the group's mobility result."""
    if pickup_is_hospital and destination_is_hospital:
        return [38] if has_w1 else []

    capabilities: list[int] = []

    if pickup_is_hospital:
        capabilities.extend(CAPABILITIES)

    if has_w1:
        capabilities.append(38)

    return capabilities


def build_runs_to_process(unique_run, run_df):
    specials = run_df[run_df["esc"].astype(str).str.contains("R=1|M=1", na=False)]
    if len(specials) <= 1:
        return [(unique_run, run_df)]

    # Each escorted passenger travels alone; everyone else in the run shares one extra booking.
    runs = [
        (f"{unique_run}_{chr(65 + i)}", run_df.loc[[idx]])
        for i, idx in enumerate(specials.index)
    ]
    rest = run_df.drop(specials.index)
    if not rest.empty:
        runs.append((f"{unique_run}_{chr(65 + len(runs))}", rest))
    return runs


def has_missing_coordinates(rdf):
    """True if any passenger has no usable pickup or drop-off coordinates."""
    return bool(rdf["from_coord_parsed"].isna().any() or rdf["to_coord_parsed"].isna().any())


def hold_group(rdf, db_name, reason):
    """Don't book this group: mark its journeys held and tell the operator."""
    ids = sorted({int(i) for i in rdf["jrny_id"].dropna()})
    print(f"Booking held ({reason}).")
    if is_dry_run():
        return
    mark_rows(db_name, list(rdf["id"].astype(int)), "held")
    send_alert(
        "Booking held",
        f"Journeys {', '.join(map(str, ids))} were NOT booked ({reason}). "
        f"Queue {db_name}, source rows {list(rdf['id'].astype(int))}. "
        "Fix the problem, then use resolve_booking.py to release those exact rows/events.",
    )


def update_point_from_row(point, row, direction):
    if row is not None:
        ghost_key = f"g_{direction.replace('_address', '')}"
        g_address = row.get(ghost_key) or row.get(direction) or ""
        postcode_key = "from_post_code" if "from" in direction else "to_post_code"
        town_key = "from_town" if "from" in direction else "to_town"
        town = row.get(town_key, "")
        post_code = row.get(postcode_key, "")
        point["address"]["text"] = trim_address_text(
            apply_ghost_name(g_address),
            town=town,
            post_code=post_code,
        )
        point["note"] = extract_middle_note(row.get(direction) or "")
        point["address"]["postCode"] = post_code
        return

def enrich_routing_points(rdf, routing):
    for point in [routing["pickup"], *routing["vias"], routing["destination"]]:
        row = rdf.loc[point.pop("_row_index")]
        direction = point.pop("_direction")
        update_point_from_row(point, row, f"{direction}_address")
    return routing


def get_pickup_due_time(passengers,routing,*,has_w1: bool):

    pickup_address = routing["pickup"]["address"]
    destination_address = routing["destination"]["address"]

    pickup_text = pickup_address["text"]
    destination_text = destination_address["text"]

    pickup_coord = pickup_address["coordinate"]
    destination_coord = destination_address["coordinate"]

    pickup_is_hospital = is_hospital(pickup_text)
    destination_is_hospital = is_hospital(destination_text)

    pickup_due_time = adjust_pickup_time(
        passengers=passengers,
        pickup_is_hospital=pickup_is_hospital,
        destination_is_hospital=destination_is_hospital,
        pickup_coord=(
            pickup_coord["latitude"],
            pickup_coord["longitude"],
        ),
        dest_coord=(
            destination_coord["latitude"],
            destination_coord["longitude"],
        ),
        pickup_text=pickup_text,
        has_w1=has_w1,
        shift_year=TEST_MODE,
    )

    if pickup_due_time:
        return pickup_due_time, pickup_is_hospital

    # Preserve the existing fallback behaviour.
    try:
        base_time = pd.to_datetime(
            passengers[0]["formatted_time"]
        )
    except Exception:
        base_time = datetime.now()

    if TEST_MODE:
        base_time = shift_datetime_one_year(base_time)

    return base_time.isoformat(), pickup_is_hospital


def build_booking_payload(routing, passengers):
    (
        name,
        primary_phone,
        job_note,
        reference,
        extra_phones,
    ) = build_metadata(passengers)

    # Calculate mobility once for this final booking group.
    has_w1 = has_w1_mobility(passengers)

    pickup_due_time, pickup_is_hospital = get_pickup_due_time(
        passengers,
        routing,
        has_w1=has_w1,
    )

    destination_text = routing["destination"]["address"]["text"]
    destination_is_hospital = is_hospital(destination_text)

    capabilities = get_capabilities(
        pickup_is_hospital=pickup_is_hospital,
        destination_is_hospital=destination_is_hospital,
        has_w1=has_w1,
    )

    appointment_time = pd.to_datetime(
        passengers[0]["formatted_time"]
    ).strftime("%H:%M")

    office_note = build_office_note(
        passengers=passengers,
        extra_phones=extra_phones,
        appt_time=appointment_time,
        pickup_is_hospital=pickup_is_hospital,
    )

    return {
        "capabilities": capabilities,
        "companyId": COMPANY_ID,
        "customerId": CUSTOMER_ID,
        "pickup": routing["pickup"],
        "vias": routing["vias"],
        "destination": {
            "address": routing["destination"]["address"],
            "completed": False,
            "note": routing["destination"]["note"],
        },
        "driverNote": job_note,
        "name": name,
        "telephoneNumber": primary_phone,
        "pickupDueTime": pickup_due_time,
        "yourReferences": {
            "yourReference1": reference,
        },
        "officeNote": office_note,
        "hold": False,
        "driverConstraints": {
            "forbiddenDrivers": FORBIDDEN_DRIVERS.copy(),
            "requestedDrivers": REQUESTED_DRIVERS.copy(),
        },
        "vehicleConstraints": {
            "forbiddenVehicles": FORBIDDEN_VEHICLES.copy(),
            "requestedVehicles": REQUESTED_VEHICLES.copy(),
        },
    }


def book_run(payload, db_name, row_ids):
    response = make_booking(payload, replacement=(db_name == REBOOKS))
    if response.get("status"):
        mark_rows(db_name, row_ids, response["status"])
    return response


def generate_json_from_df(df, db_name):
    # create a column with unique run names e.g STCPLPM2_Run 1
    df["unique_run"] = df["cost_center"].astype(str) + "_" + df["run"].astype(str)

    # Pre-parse coordinates once
    df["from_coord_parsed"] = df["from_coord"].map(coord_tuple)
    df["to_coord_parsed"] = df["to_coord"].map(coord_tuple)

    results = {}

    group_keys = ["unique_run"]
    if db_name == REBOOKS:
        group_keys += ["original_booking_id", "source_key"]
    for unique_run, run_df in df.groupby(group_keys):
        runs_to_process = build_runs_to_process(unique_run, run_df)

        for run_name, rdf in runs_to_process:
            if has_missing_coordinates(rdf):
                hold_group(rdf, db_name, "an address has no coordinates")
                results[run_name] = {"error": "missing_coordinates"}
                continue
            try:
                routing = enrich_routing_points(
                    rdf,
                    classify_run_addresses_with_corrected_vias(rdf),
                )
                passengers = rdf.to_dict(orient="records")
                results[run_name] = build_booking_payload(routing, passengers)
                results[run_name]["_cost_center"] = str(rdf.iloc[0]["cost_center"])
                if db_name == REBOOKS:
                    results[run_name]["_original_booking_id"] = int(rdf.iloc[0]["original_booking_id"])
                    results[run_name]["_event_ids"] = list(rdf["id"].astype(int))

                try:
                    book_run(results[run_name], db_name, list(rdf["id"].astype(int)))
                except Exception as e:
                    # Type only: exception text can carry URLs (with the HERE key) or addresses.
                    print(f"[ERROR] Booking failed for run {run_name}: {type(e).__name__}")
                    results[run_name]["booking_error"] = type(e).__name__

            except Exception as e:
                print(f"[ERROR] Run {run_name} failed: {type(e).__name__}")
                hold_group(rdf, db_name, "route_validation_failed")
                results[run_name] = {"error": type(e).__name__}


    return results
