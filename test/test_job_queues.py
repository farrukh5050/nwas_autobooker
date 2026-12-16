def test_job_queues_checked_independently():
    import ast
    from pathlib import Path
    from types import SimpleNamespace
    from typing import Any
    from unittest.mock import Mock, call

    project_root = Path(__file__).resolve().parents[1]
    source_path = project_root / "get_address_from_ghost.py"

    source = source_path.read_text(encoding="utf-8-sig")
    parsed = ast.parse(source, filename=str(source_path))

    definitions: list[ast.stmt] = [
        node
        for node in parsed.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "main"
    ]

    if len(definitions) != 1:
        raise AssertionError(
            "Expected exactly one main() function."
        )

    normal_model = object()
    rebook_model = object()

    namespace: dict[str, Any] = {
        "JOURNEYS": normal_model,
        "REBOOKS": rebook_model,
        "run_memo": {},
        "reference_cache": {},
    }

    isolated_module = ast.Module(
        body=definitions,
        type_ignores=[],
    )

    # Load only main(), avoiding application imports and side effects.
    exec(
        compile(isolated_module, str(source_path), "exec"),
        namespace,
    )

    cases = [
        (True, True),
        (True, False),
        (False, True),
        (False, False),
    ]

    for normal_empty, rebook_empty in cases:
        normal_jobs = SimpleNamespace(empty=normal_empty)
        rebook_jobs = SimpleNamespace(empty=rebook_empty)

        load_jobs = Mock(
            side_effect=[normal_jobs, rebook_jobs]
        )
        process_jobs = Mock()

        namespace["load_jobs_to_process"] = load_jobs
        namespace["process_file"] = process_jobs

        namespace["main"]()

        # Both queues must always be checked, in order.
        if load_jobs.call_args_list != [
            call(normal_model),
            call(rebook_model),
        ]:
            raise AssertionError(
                "Both job queues were not checked exactly once."
            )

        expected_processing = []

        if not normal_empty:
            expected_processing.append(
                call(normal_jobs, db_name=normal_model)
            )

        if not rebook_empty:
            expected_processing.append(
                call(rebook_jobs, db_name=rebook_model)
            )

        if process_jobs.call_args_list != expected_processing:
            raise AssertionError(
                "Incorrect queue processing for "
                f"normal_empty={normal_empty}, "
                f"rebook_empty={rebook_empty}."
            )
