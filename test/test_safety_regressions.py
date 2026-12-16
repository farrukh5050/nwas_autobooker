"""Offline regressions using synthetic journeys and mocked services."""
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
import requests


def address(postcode="M1 1AA", text="1 TEST STREET"):
    return {"text": text, "coordinate": {"latitude": 53.5, "longitude": -2.2},
            "zone": {"id": 7}, "town": "TEST TOWN", "postCode": postcode}


@pytest.fixture
def ghost(monkeypatch):
    import get_address_from_ghost as module
    module.run_memo.clear()
    monkeypatch.setattr(module, "apply_ghost_name", lambda value: value)
    monkeypatch.setattr(module, "db_lookup", Mock(return_value=(None, set())))
    monkeypatch.setattr(module, "db_touch", Mock())
    monkeypatch.setattr(module, "db_insert", Mock())
    monkeypatch.setattr(module, "session", Mock())
    yield module
    module.run_memo.clear()


def test_cached_and_retrieved_postcode_mismatches_are_rejected(ghost):
    wrong = address("M2 2BB")
    ghost.db_lookup.return_value = wrong, {"1 TEST STREET, M1 1AA"}
    ghost.session.get.return_value = SimpleNamespace(status_code=200, json=lambda: [wrong])
    assert ghost.fetch_address("journeys", "1 TEST STREET, M1 1AA", 1) is None
    ghost.db_insert.assert_not_called()
    ghost.db_touch.assert_not_called()


def test_address_candidates_are_checked_individually(ghost):
    right = address()
    ghost.session.get.return_value = SimpleNamespace(status_code=200, json=lambda: [address("M2 2BB"), right])
    assert ghost.fetch_address("journeys", "1 TEST STREET, M1 1AA", 1) == right
    ghost.db_insert.assert_called_once()


def test_explicit_hospital_alias_can_change_postcode(ghost, monkeypatch):
    monkeypatch.setattr(ghost, "apply_ghost_name", lambda value: "TEST HOSPITAL, M2 2BB")
    result = address("M2 2BB", "TEST HOSPITAL")
    ghost.session.get.return_value = SimpleNamespace(status_code=200, json=lambda: result)
    assert ghost.fetch_address("journeys", "OLD HOSPITAL, M1 1AA", 1) == result


@pytest.mark.parametrize("coordinate", [{}, {"latitude": float("nan"), "longitude": 0},
                                         {"latitude": 91, "longitude": 0}])
def test_bad_address_coordinates_are_rejected(ghost, coordinate):
    assert not ghost.address_matches({**address(), "coordinate": coordinate}, "M1 1AA")


def route_frame():
    return pd.DataFrame([
        {"id": 11, "jrny_id": 1, "cost_center": "STC1", "run": "Run 1", "esc": "",
         "from_coord": "53.5,-2.2", "to_coord": "53.6,-2.3", "from_norm": "1 TEST STREET",
         "to_norm": "TEST HOSPITAL", "from_town": "TEST", "to_town": "TEST",
         "g_from": "1 TEST STREET", "g_to": "TEST HOSPITAL", "from_address": "1 TEST STREET",
         "to_address": "TEST HOSPITAL", "from_post_code": "M1 1AA", "to_post_code": "M2 2BB"},
        {"id": 12, "jrny_id": 2, "cost_center": "STC1", "run": "Run 1", "esc": "",
         "from_coord": "53.5,-2.2", "to_coord": "53.6,-2.3", "from_norm": "2 TEST STREET",
         "to_norm": "TEST HOSPITAL", "from_town": "TEST", "to_town": "TEST",
         "g_from": "2 TEST STREET", "g_to": "TEST HOSPITAL", "from_address": "2 TEST STREET",
         "to_address": "TEST HOSPITAL", "from_post_code": "M1 1AB", "to_post_code": "M2 2BB"},
    ])


def here_response(url, *, params, timeout):
    steps = []
    for name in ("start", *sorted(k for k in params if k.startswith("destination")), "end"):
        waypoint_id, coord = params[name].split(";")
        lat, lng = map(float, coord.split(","))
        steps.append({"id": waypoint_id, "lat": lat, "lng": lng})
    return SimpleNamespace(status_code=200, json=lambda: {"results": [{"waypoints": steps}]})


def test_distinct_addresses_at_same_coordinates_survive_routing(monkeypatch):
    import here_routing_v8 as hr
    monkeypatch.setattr(hr.requests, "get", here_response)
    monkeypatch.setattr(hr, "apply_ghost_name", lambda value: value)
    df = route_frame()
    routing = hr.enrich_routing_points(df, hr.classify_run_addresses_with_corrected_vias(df))
    pickups = [routing["pickup"], *routing["vias"]]
    assert {p["address"]["text"] for p in pickups} == {"1 TEST STREET", "2 TEST STREET"}
    assert {p["address"]["postCode"] for p in pickups} == {"M1 1AA", "M1 1AB"}


def test_incomplete_here_response_holds_the_whole_group(monkeypatch):
    import here_routing_v8 as hr
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setattr(hr.requests, "get", lambda *a, **k: SimpleNamespace(
        status_code=200, json=lambda: {"results": [{"waypoints": [{"id": "wp0"}]}]}))
    mark, book = Mock(), Mock()
    monkeypatch.setattr(hr, "mark_rows", mark)
    monkeypatch.setattr(hr, "make_booking", book)
    monkeypatch.setattr(hr, "send_alert", Mock())
    hr.generate_json_from_df(route_frame(), "journeys")
    mark.assert_called_once_with("journeys", [11, 12], "held")
    book.assert_not_called()


def test_time_change_to_earlier_clock_time_uses_latest_source_event():
    from update_booking_time import find_latest_times
    df = pd.DataFrame([
        {"id": 10, "jrny_id": 1, "formatted_time": "2030-01-15T12:00:00+00:00"},
        {"id": 11, "jrny_id": 1, "formatted_time": "2030-01-15T10:00:00+00:00"},
    ])
    result = find_latest_times(df, {"all": "500"})["500"]
    assert result["new_time"] == "2030-01-15T10:00:00+00:00"
    assert result["event_ids"] == [10, 11]


def test_temporary_amendment_fetch_failure_leaves_event_pending(monkeypatch):
    import update_booking_time as updates
    monkeypatch.setenv("DRY_RUN", "false")
    http, mark = Mock(), Mock()
    http.get.return_value.status_code = 503
    monkeypatch.setattr(updates, "session", http)
    monkeypatch.setattr(updates, "mark_rows", mark)
    updates.update_booking_time("500", "2030-01-15T10:00:00+00:00", [1], [21])
    http.post.assert_not_called()
    mark.assert_not_called()


def test_lost_amendment_response_holds_only_submitted_events(monkeypatch):
    import update_booking_time as updates
    monkeypatch.setenv("DRY_RUN", "false")
    http, mark = Mock(), Mock()
    http.get.return_value = SimpleNamespace(status_code=200, json=lambda: {"capabilities": [35, 38, 7]})
    http.post.side_effect = requests.Timeout()
    monkeypatch.setattr(updates, "session", http)
    monkeypatch.setattr(updates, "mark_rows", mark)
    monkeypatch.setattr(updates, "send_alert", Mock())
    updates.update_booking_time("500", "2030-01-15T10:00:00+00:00", [1], [21])
    assert http.post.call_args.kwargs["json"]["capabilities"] == [38, 7]
    mark.assert_called_once_with("updates", [21], "held")
    assert updates.retry.allowed_methods == ["GET"]


def test_dry_run_stale_recovery_and_holds_have_no_side_effects(monkeypatch):
    import book_taxis as book
    import here_routing_v8 as hr
    monkeypatch.setenv("DRY_RUN", "true")
    db, mark, alert = Mock(side_effect=AssertionError("Unexpected database use")), Mock(), Mock()
    monkeypatch.setattr(book, "session_scope", db)
    monkeypatch.setattr(book, "send_alert", alert)
    monkeypatch.setattr(hr, "mark_rows", mark)
    monkeypatch.setattr(hr, "send_alert", alert)
    assert book.recover_stale_bookings() == 0
    hr.hold_group(route_frame(), "journeys", "synthetic")
    mark.assert_not_called()
    alert.assert_not_called()


def test_worker_loads_without_importing_selenium():
    import os
    import subprocess
    import sys
    env = {**os.environ, "ROLE": "worker", "PYTHON_DOTENV_DISABLED": "1"}
    result = subprocess.run([sys.executable, "-c",
        "import sys, run_all; assert len(run_all.load_tasks()) == 3; "
        "assert 'selenium' not in sys.modules; assert 'get_nwas_data' not in sys.modules"],
        env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
