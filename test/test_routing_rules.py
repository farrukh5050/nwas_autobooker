"""Characterisation tests: they pin what the routing rules do TODAY, using synthetic data only.

Functions are lifted out of here_routing_v8.py with ast, so no database, network or .env is needed.
"""
import ast
import html
import re
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

SOURCE = Path(__file__).resolve().parents[1] / "here_routing_v8.py"
NAMES = {
    "build_runs_to_process", "is_hospital", "build_metadata", "clean_note", "normalize_phone",
    "build_office_note", "extract_middle_note", "trim_address_text", "adjust_pickup_time",
    "has_missing_coordinates",
}
POSTCODE_RE = re.compile(r"^[A-Z]{1,2}\d{1,2}[A-Z]?\s*\d[A-Z]{2}$", re.IGNORECASE)


@pytest.fixture(scope="module")
def rules():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8-sig"))
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in NAMES]
    assert {f.name for f in funcs} == NAMES
    ns = {
        "pd": pd, "re": re, "html": html, "timedelta": timedelta, "POSTCODE_RE": POSTCODE_RE,
        "geodesic": Mock(),
        "apply_ghost_name": lambda text: text,
        "get_time_adjustment": lambda name: ("1 test st", 10) if name == "MR X" else None,
        "shift_datetime_one_year": Mock(side_effect=AssertionError("unexpected")),
    }
    exec(compile(ast.Module(body=funcs, type_ignores=[]), str(SOURCE), "exec"), ns)
    return SimpleNs(ns)


class SimpleNs:
    def __init__(self, ns):
        self.ns = ns

    def __getattr__(self, name):
        return self.ns[name]


def test_hospital_keywords(rules):
    assert rules.is_hospital("St Mary's Hospital, Manchester")
    assert rules.is_hospital("Manchester Royal Infirmary")
    assert not rules.is_hospital("12 High Street, Bury")
    assert rules.is_hospital("Radcliffe Primary Care Centre")  # fixed: the keyword used to have capitals and never matched


def test_runs_without_two_escorts_stay_whole(rules):
    df = pd.DataFrame({"esc": ["", "R=1", ""], "jrny_id": [1, 2, 3]})
    [(name, run)] = rules.build_runs_to_process("STC1_Run 1", df)
    assert name == "STC1_Run 1" and list(run["jrny_id"]) == [1, 2, 3]


def test_two_escorts_split_the_run(rules):
    df = pd.DataFrame({"esc": ["R=1", "", "M=1", ""], "jrny_id": [1, 2, 3, 4]})
    runs = rules.build_runs_to_process("STC1_Run 1", df)
    assert [name for name, _ in runs] == ["STC1_Run 1_A", "STC1_Run 1_B", "STC1_Run 1_C"]
    # Each escorted passenger travels alone; everyone else shares one extra booking (fixed: they used to be dropped).
    assert [list(run["jrny_id"]) for _, run in runs] == [[1], [3], [2, 4]]


def test_two_escorts_and_nobody_else_adds_no_extra_run(rules):
    df = pd.DataFrame({"esc": ["R=1", "M=1"], "jrny_id": [1, 2]})
    assert [list(run["jrny_id"]) for _, run in rules.build_runs_to_process("X", df)] == [[1], [2]]


def test_missing_coordinates(rules):
    ok = pd.DataFrame({"from_coord_parsed": [(1.0, 2.0)], "to_coord_parsed": [(3.0, 4.0)]})
    assert not rules.has_missing_coordinates(ok)
    for column in ("from_coord_parsed", "to_coord_parsed"):
        bad = ok.copy()
        bad[column] = [None]
        assert rules.has_missing_coordinates(bad)


def test_metadata(rules):
    passengers = [
        {"name": "A B", "esc": "", "phone_number": "7123456789", "jrny_id": 1, "notes": ""},
        {"name": "C D", "esc": "R=1", "phone_number": "07700900001", "jrny_id": 2, "notes": "Needs  ramp &"},
    ]
    names, phone, note, refs, extras = rules.build_metadata(passengers)
    assert names == "A B + C D + 1"  # " + 1" marks an escort
    assert phone == "07123456789"  # padded to 11 digits
    assert extras == ["07700900001"]
    assert note == "Needs ramp"  # special characters removed, whitespace collapsed
    assert refs == "1 + 2"


def test_metadata_defaults(rules):
    _, _, note, refs, extras = rules.build_metadata(
        [{"name": "A B", "esc": "", "phone_number": float("nan"), "jrny_id": 7, "notes": ""}]
    )
    assert (note, refs, extras) == ("Please go inside", "7", [])


def test_office_note(rules):
    passengers = [
        {"name": "A B", "phone_number": "07123456789"},
        {"name": "C D", "phone_number": "07700900001"},
    ]
    assert rules.build_office_note(passengers, ["07700900001"], "10:30", False) == "APPT Time 10:30 | C D: 07700900001"
    assert rules.build_office_note(passengers, ["07700900001"], "10:30", True) == "C D: 07700900001"
    assert rules.build_office_note(passengers[:1], [], "10:30", True) == "APPT Time 10:30"


def test_address_notes_and_trimming(rules):
    assert rules.extract_middle_note("Flat 2, 10 High St, M1 1AA") == "Flat 2, 10 High St"
    assert rules.extract_middle_note("1 High St, Bury, M1 1AA") == "Bury"
    assert rules.trim_address_text("1 High St, Manchester, M1 1AA", town="Manchester", post_code="M1 1AA") == "1 High St"


def _passenger(name, from_address, time):
    return {"name": name, "from_address": from_address, "formatted_time": time}


def test_pickup_time_rules(rules):
    rules.ns["geodesic"].return_value = type("D", (), {"miles": 5})()
    coords = ((0.0, 0.0), (1.0, 1.0))
    t = "2030-07-15T10:30:00+01:00"

    def run(passengers, pickup_is_hospital, destination_is_hospital, pickup_text="X", has_w1=False):
        return rules.adjust_pickup_time(
            passengers, pickup_is_hospital, destination_is_hospital, *coords, pickup_text, has_w1=has_w1
        )

    # Home pickup: 45 minutes before the appointment.
    assert run([_passenger("A", "1 High St", t)], False, True) == "2030-07-15T09:45:00+01:00"
    # Over 10 miles: 60 minutes.
    rules.ns["geodesic"].return_value = type("D", (), {"miles": 11})()
    assert run([_passenger("A", "1 High St", t)], False, True) == "2030-07-15T09:30:00+01:00"
    rules.ns["geodesic"].return_value = type("D", (), {"miles": 5})()
    # Wheelchair adds 40 minutes.
    assert run([_passenger("A", "1 High St", t)], False, True, has_w1=True) == "2030-07-15T09:05:00+01:00"
    # Hospital to hospital: 45 minutes.
    assert run([_passenger("A", "HOSP", t)], True, True, "HOSP") == "2030-07-15T09:45:00+01:00"
    # Hospital pickup, home destination: leaves at the booked time, and only passengers from that hospital count.
    mixed = [_passenger("A", "OTHER", "2030-07-15T09:00:00+01:00"), _passenger("B", "HOSP", "2030-07-15T11:00:00+01:00")]
    assert run(mixed, True, False, "HOSP") == "2030-07-15T11:00:00+01:00"
    # Earliest appointment wins in a shared run.
    shared = [_passenger("A", "1 High St", "2030-07-15T11:00:00+01:00"), _passenger("B", "2 High St", t)]
    assert run(shared, False, True) == "2030-07-15T09:45:00+01:00"
    # A named adjustment applies only when the pickup address matches (case-insensitive).
    assert run([_passenger("MR X", "1 Test St", t)], False, True) == "2030-07-15T09:55:00+01:00"
    assert run([_passenger("MR X", "9 Other St", t)], False, True) == "2030-07-15T09:45:00+01:00"
    # Nobody eligible: no time (the caller falls back to the first passenger's time).
    assert run([_passenger("A", "OTHER", t)], True, False, "HOSP") is None
