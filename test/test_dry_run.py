def test_dry_run_guards():
    import ast
    import os
    from datetime import datetime
    from pathlib import Path
    from unittest.mock import Mock, patch

    project_root = Path(__file__).resolve().parents[1]

    functions_to_load = {
        "book_taxis.py": {
            "is_dry_run",
            "make_booking",
        },
        "update_booking_time.py": {
            "update_booking_time",
            "process_cancel_jobs",
        },
    }

    namespace = {
        "os": os,
        "datetime": datetime,
        "COMPANY_ID": 1,
        "CUSTOMER_ID": "SYNTHETIC_CUSTOMER",
        "FORBIDDEN_DRIVERS": [],
        "REQUESTED_DRIVERS": [],
        "FORBIDDEN_VEHICLES": [],
        "REQUESTED_VEHICLES": [],
    }

    # Compile only the requested functions, excluding module-level
    # imports, configuration loading, connections, and execution.
    for filename, function_names in functions_to_load.items():
        source_path = project_root / filename
        source = source_path.read_text(encoding="utf-8-sig")
        parsed = ast.parse(source, filename=filename)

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
                f"Missing functions in {filename}: "
                f"{', '.join(sorted(missing))}"
            )

        isolated_module = ast.Module(
            body=definitions,
            type_ignores=[],
        )

        exec(
            compile(isolated_module, filename, "exec"),
            namespace,
        )

    synthetic_booking = {
        "pickup": {
            "address": {
                "text": "SYNTHETIC PICKUP",
            },
        },
        "destination": {
            "address": {
                "text": "SYNTHETIC DESTINATION",
            },
        },
        "pickupDueTime": "2030-01-15T10:00:00+00:00",
        "yourReferences": {
            "yourReference1": "900001",
        },
    }

    # Check the safe default and every accepted true value.
    for setting in (None, "true", "1", "yes", " TRUE "):
        environment = (
            {} if setting is None else {"DRY_RUN": setting}
        )

        http_session = Mock()

        for method_name in ("get", "post", "delete"):
            getattr(http_session, method_name).side_effect = (
                AssertionError("Unexpected HTTP request")
            )

        guarded_helpers = {
            name: Mock(
                side_effect=AssertionError(
                    f"Unexpected helper call: {name}"
                )
            )
            for name in (
                "claim_booking",
                "finish_booking",
                "send_alert",
                "mark_jrny_ids_booked",
                "get_booking_id_for_jid",
            )
        }

        namespace["session"] = http_session
        namespace.update(guarded_helpers)

        # Clear inherited environment variables during each check.
        # patch.dict restores them afterwards.
        with patch.dict(os.environ, environment, clear=True):
            result = namespace["make_booking"](
                synthetic_booking
            )

            if result["reason"] != "dry_run":
                raise AssertionError(
                    "Booking did not report dry-run."
                )

            if result["status"] is not None:
                raise AssertionError(
                    "Dry-run must not change journey status."
                )

            if result["bookingId"] is not None:
                raise AssertionError(
                    "Dry-run must not create a booking ID."
                )

            namespace["update_booking_time"](
                booking_id="SYNTHETIC_BOOKING",
                new_time="2030-01-15T11:00:00+00:00",
                jrny_ids=[900001],
            )

            # None intentionally proves the guard returns before
            # inspecting the dataframe or booking log.
            namespace["process_cancel_jobs"](
                jobs_to_cancel_df=None,
                booking_log=None,
            )

        for method_name in ("get", "post", "delete"):
            getattr(
                http_session,
                method_name,
            ).assert_not_called()

        for helper in guarded_helpers.values():
            helper.assert_not_called()


def test_invalid_dry_run_values():
    import ast
    import os
    from pathlib import Path
    from typing import Any
    from unittest.mock import Mock, patch

    project_root = Path(__file__).resolve().parents[1]

    functions_to_load = {
        "book_taxis.py": {
            "is_dry_run",
            "make_booking",
        },
        "update_booking_time.py": {
            "update_booking_time",
            "process_cancel_jobs",
        },
    }

    namespace: dict[str, Any] = {"os": os}

    for filename, function_names in functions_to_load.items():
        source = (project_root / filename).read_text(
            encoding="utf-8-sig"
        )
        parsed = ast.parse(source, filename=filename)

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
                f"Missing functions in {filename}: "
                f"{', '.join(sorted(missing))}"
            )

        isolated_module = ast.Module(
            body=definitions,
            type_ignores=[],
        )

        exec(
            compile(isolated_module, filename, "exec"),
            namespace,
        )

    invalid_values = (
        "",
        " ",
        "tru",
        "flase",
        "enabled",
        "disabled",
        "2",
        "none",
    )

    for value in invalid_values:
        http_session = Mock()

        for method_name in ("get", "post", "delete"):
            getattr(http_session, method_name).side_effect = (
                AssertionError("Unexpected HTTP request")
            )

        guarded_helpers = {
            name: Mock(
                side_effect=AssertionError(
                    f"Unexpected helper call: {name}"
                )
            )
            for name in (
                "claim_booking",
                "finish_booking",
                "send_alert",
                "mark_jrny_ids_booked",
                "get_booking_id_for_jid",
            )
        }

        namespace["session"] = http_session
        namespace.update(guarded_helpers)

        calls = (
            ("is_dry_run", ()),
            ("make_booking", (None,)),
            ("update_booking_time", (None, None, None)),
            ("process_cancel_jobs", (None, None)),
        )

        with patch.dict(
            os.environ,
            {"DRY_RUN": value},
            clear=True,
        ):
            for function_name, arguments in calls:
                try:
                    namespace[function_name](*arguments)
                except ValueError as error:
                    if "DRY_RUN" not in str(error):
                        raise AssertionError(
                            f"{function_name} raised an unrelated "
                            "ValueError."
                        ) from error
                else:
                    raise AssertionError(
                        f"{function_name} accepted invalid "
                        f"DRY_RUN value: {value!r}"
                    )

        for method_name in ("get", "post", "delete"):
            getattr(
                http_session,
                method_name,
            ).assert_not_called()

        for helper in guarded_helpers.values():
            helper.assert_not_called()