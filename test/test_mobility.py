def test_mobility_calculated_once():
    import ast
    from datetime import datetime, timedelta
    from pathlib import Path
    from types import SimpleNamespace
    from typing import Any
    from unittest.mock import Mock

    import pandas as pd

    project_root = Path(__file__).resolve().parents[1]
    source_path = project_root / "here_routing_v8.py"

    function_names = {
        "has_w1_mobility",
        "adjust_pickup_time",
        "get_pickup_due_time",
        "get_capabilities",
        "build_booking_payload",
    }

    source = source_path.read_text(encoding="utf-8-sig")
    parsed = ast.parse(source, filename=str(source_path))

    definitions: list[ast.stmt] = [
        node
        for node in parsed.body
        if isinstance(node, ast.FunctionDef)
        and node.name in function_names
    ]

    found = {
        node.name
        for node in definitions
        if isinstance(node, ast.FunctionDef)
    }

    missing = function_names - found

    if missing:
        raise AssertionError(
            f"Missing functions: {', '.join(sorted(missing))}"
        )

    namespace: dict[str, Any] = {
        "pd": pd,
        "datetime": datetime,
        "timedelta": timedelta,
        "TEST_MODE": False,
        "CAPABILITIES": [35],
        "COMPANY_ID": 1,
        "CUSTOMER_ID": "SYNTHETIC_CUSTOMER",
        "FORBIDDEN_DRIVERS": [],
        "REQUESTED_DRIVERS": [],
        "FORBIDDEN_VEHICLES": [],
        "REQUESTED_VEHICLES": [],
        "get_time_adjustment": lambda name: None,
        "apply_ghost_name": lambda text: text,
        "is_hospital": lambda text: text == "SYNTHETIC HOSPITAL",
        "build_metadata": Mock(
            return_value=(
                "SYNTHETIC PASSENGER",
                "",
                "SYNTHETIC NOTE",
                "900001",
                [],
            )
        ),
        "build_office_note": Mock(
            return_value="SYNTHETIC OFFICE NOTE"
        ),
        "shift_datetime_one_year": Mock(
            side_effect=AssertionError(
                "Unexpected test-year adjustment"
            )
        ),
    }

    isolated_module = ast.Module(
        body=definitions,
        type_ignores=[],
    )

    exec(
        compile(isolated_module, str(source_path), "exec"),
        namespace,
    )

    # Keep originals so each case gets fresh call-count spies.
    originals = {
        name: namespace[name]
        for name in function_names
    }

    appointment = datetime.fromisoformat(
        "2030-01-15T12:00:00+00:00"
    )

    mobility_cases = [
        (["A1"], False),
        (["W1"], True),
        (["EW1"], True),
        (["A1", "EW1"], True),
        (["W1", "EW1"], True),
    ]

    # Pickup hospital, destination hospital, miles, base deduction.
    route_cases = [
        (False, True, 10, 45),
        (False, True, 11, 60),
        (False, False, 10, 45),
        (True, False, 10, 0),
        (True, True, 10, 45),
    ]

    for mobility_codes, expected_has_w1 in mobility_cases:
        for (
            pickup_is_hospital,
            destination_is_hospital,
            miles,
            base_minutes,
        ) in route_cases:
            namespace.update(originals)

            mobility_spy = Mock(
                wraps=originals["has_w1_mobility"]
            )
            timing_spy = Mock(
                wraps=originals["adjust_pickup_time"]
            )
            capabilities_spy = Mock(
                wraps=originals["get_capabilities"]
            )

            namespace["has_w1_mobility"] = mobility_spy
            namespace["adjust_pickup_time"] = timing_spy
            namespace["get_capabilities"] = capabilities_spy

            namespace["geodesic"] = Mock(
                return_value=SimpleNamespace(miles=miles)
            )

            pickup_text = (
                "SYNTHETIC HOSPITAL"
                if pickup_is_hospital
                else "SYNTHETIC HOME"
            )
            destination_text = (
                "SYNTHETIC HOSPITAL"
                if destination_is_hospital
                else "SYNTHETIC DESTINATION"
            )

            passengers = [
                {
                    "mob": mobility,
                    "formatted_time": appointment.isoformat(),
                    "name": f"SYNTHETIC PASSENGER {index}",
                    "from_address": pickup_text,
                }
                for index, mobility in enumerate(mobility_codes)
            ]

            routing = {
                "pickup": {
                    "address": {
                        "text": pickup_text,
                        "coordinate": {
                            "latitude": 0.0,
                            "longitude": 0.0,
                        },
                    },
                },
                "destination": {
                    "address": {
                        "text": destination_text,
                        "coordinate": {
                            "latitude": 1.0,
                            "longitude": 1.0,
                        },
                    },
                    "note": "",
                },
                "vias": [],
            }

            payload = namespace["build_booking_payload"](
                routing,
                passengers,
            )

            mobility_spy.assert_called_once_with(passengers)
            timing_spy.assert_called_once()
            capabilities_spy.assert_called_once_with(
                pickup_is_hospital=pickup_is_hospital,
                destination_is_hospital=destination_is_hospital,
                has_w1=expected_has_w1,
            )

            if (
                timing_spy.call_args.kwargs["has_w1"]
                is not expected_has_w1
            ):
                raise AssertionError(
                    "Timing received the wrong mobility result."
                )

            wheelchair_minutes = 40 if expected_has_w1 else 0

            expected_time = appointment - timedelta(
                minutes=base_minutes + wheelchair_minutes
            )

            actual_time = datetime.fromisoformat(
                payload["pickupDueTime"]
            )

            if actual_time != expected_time:
                raise AssertionError(
                    f"Wrong pickup time for {mobility_codes}: "
                    f"expected {expected_time.isoformat()}, "
                    f"got {actual_time.isoformat()}"
                )

            if pickup_is_hospital and destination_is_hospital:
                expected_capabilities = (
                    [38] if expected_has_w1 else []
                )
            else:
                expected_capabilities = (
                    [35] if pickup_is_hospital else []
                )

                if expected_has_w1:
                    expected_capabilities.append(38)

            if payload["capabilities"] != expected_capabilities:
                raise AssertionError(
                    f"Wrong capabilities for {mobility_codes}: "
                    f"expected {expected_capabilities}, "
                    f"got {payload['capabilities']}"
                )