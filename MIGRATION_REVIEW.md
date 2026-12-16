# NWAS Auto-booker PostgreSQL Migration Review

Review date: 11 December 2026  
Branch: `migration/postgresql`  
Status: Review complete; implementation awaiting approval.

## Scope and safeguards

The review covered application source, database modules, test scripts, the packaging specification, and Git configuration.

No application files were modified during the review. Environment files, databases, Excel workbooks, booking JSON, and production records were not read. No application-service requests or live bookings were made. This Markdown report was subsequently created at the user's request.

Static syntax parsing passed for all 17 Python source files. Application imports and tests were deliberately not executed because some have connection or booking side effects. Deployment settings and the actual PostgreSQL schema were not inspected.

## Overall assessment

The migration has a useful foundation, but the application still runs through the old SQLite workflow and is not ready for Railway deployment. The largest gaps are durable booking history, safe retry handling, dry-run protection, and preservation of cancellation/rebooking behaviour.

## Existing progress

- `database/postgres.py` uses SQLAlchemy's `DeclarativeBase`, Psycopg 3 URL normalization, connection checks, and a session context manager with commit/rollback handling.
- `Journey` uses SQLAlchemy 2.0 typed mappings, a service date, timezone-aware timestamp columns, a status enum, and useful indexes.
- Its database uniqueness constraint is a useful starting point for ingestion deduplication.
- `.gitignore` excludes environment files, local data, databases, and build output. The tracked-file inventory contained none of those excluded categories.
- The scraper already has headless Chrome options and browser cleanup logic.

## Findings by priority

| Priority | Finding | Consequence |
|---|---|---|
| Critical | PostgreSQL is disconnected from the application | Operational database work still uses SQLite. |
| Critical | No effective dry-run mode | `TEST_MODE` changes dates but still allows live Autocab operations. |
| Critical | Booking deduplication depends on local JSON | Restarts, concurrent workers, and uncertain API outcomes can produce duplicates. |
| High | Cancellation/rebooking flow has existing defects | Replacement bookings can be missed, and failed cancellations can appear completed. |
| High | Service-date isolation is incomplete | Retaining historical rows would allow old work to be selected or updated. |
| High | Sensitive information can reach files, logs, and email | Deployment would retain the current disclosure paths. |
| High | Docker, dependency manifests, and Alembic are absent | The repository cannot yet reproduce the intended deployment. |

### 1. PostgreSQL is not wired into the application

The scheduler, scraper, address enrichment, booking updates, and database helpers import `database.database` and the old models. That module still creates SQLite tables and executes SQLite PRAGMAs.

The PostgreSQL `Base` is separate from the old `Base`; adding `Journey` does not migrate or replace existing tables.

References: `database/database.py:13`, `database/db_conn.py:7`, `run_all.py:6`.

### 2. The new schema represents only part of the workflow

`Journey` does not yet provide persistent equivalents for:

- Autocab bookings and their journey membership.
- Booking attempts and uncertain outcomes.
- Cancellation, time-change, and replacement-booking history.
- Address cache entries.
- Hospital aliases and patient/address time adjustments.
- Processing runs and recovery of interrupted work.

Its uniqueness key is `(service_date, cost_center, jrny_id)`, whereas existing ingestion deduplicates using journey ID and formatted time within a cost centre. This changes how time amendments are represented and needs an explicit design.

Its status enum cannot directly accept existing operational values such as `error` and `updated`. Source journey status, processing status, and booking-operation status should be distinguished.

Reference: `database/pg_models/journey.py:20`.

### 3. Alembic is not configured

No Alembic configuration, migration environment, or revisions exist. Installing Alembic does not establish schema management.

The migration environment must import all models and supply their metadata. Generated revisions require review, particularly for data transformations and enum changes.

Source: [Alembic autogeneration documentation](https://alembic.sqlalchemy.org/en/latest/autogenerate.html).

### 4. SQLite and handwritten SQL remain in the address cache

`get_address_from_ghost.py` opens a persistent SQLite connection at import time and contains handwritten `CREATE TABLE`, `SELECT`, `UPDATE`, and `INSERT OR REPLACE` statements.

This cache must also move to PostgreSQL ORM operations. Replacing only the main database would leave a runtime SQLite dependency.

Reference: `get_address_from_ghost.py:41`.

### 5. Excel remains a runtime dependency

Address enrichment loads hospital aliases from Excel. Routing loads both hospital aliases and time adjustments at import time. Missing routing workbooks can prevent the scheduler from starting.

The scraper imports `openpyxl` and retains an Excel-reset helper. Pandas can remain for HTML parsing and transformations; removing Excel does not require removing Pandas.

Replacement rule storage must preserve alias precedence and time-adjustment matching. Workbook contents were not inspected.

References: `get_address_from_ghost.py:120`, `here_routing_v8.py:53`, `get_nwas_data.py:262`.

### 6. Duplicate prevention is not restart-safe or concurrency-safe

`make_booking()` checks a local daily JSON file, sends the booking, and only then records success. There is no database claim before submission.

Failure cases include:

- Autocab accepts a booking, but the response is lost.
- The process stops after acceptance but before logging.
- Two workers both pass the duplicate check.
- A container restart loses its local files.

The check matches only the exact set of journey IDs. Partially overlapping or changed groups can bypass it. Atomic file replacement protects file integrity but does not make the booking sequence transactional.

A PostgreSQL uniqueness constraint alone cannot guarantee exactly-once external booking. The design needs persistent attempts and reconciliation of uncertain outcomes. Any Autocab-supported idempotency or reference lookup capability must be verified before relying on it.

References: `book_taxis.py:60`, `book_taxis.py:164`, `book_taxis.py:178`, `book_taxis.py:226`.

### 7. TEST_MODE is not dry-run

Routing shifts dates forward when `TEST_MODE` is enabled but still calls `make_booking()`, which performs a live POST. Time updates and cancellations remain live too.

Dry-run needs a shared guard around every Autocab mutation: create, amend, and cancel. Simulated results must not become genuine booking records or mark live work completed.

References: `here_routing_v8.py:649`, `book_taxis.py:178`, `update_booking_time.py:88`, `update_booking_time.py:183`.

### 8. Daily deletion must be replaced throughout the query flow

The scheduler deletes all three operational tables daily. Job selection has no service-date filter, and `mark_jrny_ids_booked()` updates by journey ID alone.

Retaining history without changing these queries would select historical work and update unrelated rows. Run grouping must include service date once multiple dates coexist.

Date handling mixes London-aware and host-local calculations, including the scraper's selected date and booking-log filenames. A shared London service-date context is needed.

References: `run_all.py:24`, `database/db_conn.py:368`, `get_address_from_ghost.py:349`, `update_booking_time.py:195`.

### 9. Cancellation/rebooking contains existing correctness issues

- Address processing returns immediately when there are no normal unbooked jobs, so pending rebooks are never checked.
- Replacement bookings run before the scheduler's cancellation step.
- Cancellation rows are marked `updated` even when DELETE fails or raises.
- Multiple cancelled journeys in one booking can trigger repeated DELETE requests.
- Booking lookup assumes the highest numeric booking ID is the latest.
- Update ingestion deduplicates without including update type, potentially suppressing distinct events sharing a journey and time.

These require explicit regression cases and agreement on intended behaviour.

References: `get_address_from_ghost.py:358`, `run_all.py:136`, `update_booking_time.py:151`, `update_booking_time.py:166`, `database/db_conn.py:232`.

### 10. W1/EW1 is calculated twice per generated booking group

Pickup-time adjustment and capability selection independently calculate `has_w1`. Compute it once after the run's final passenger grouping, then pass the result to both functions.

Existing behaviour applies an additional 40-minute pickup adjustment and capability `38`. These outputs need regression coverage.

References: `here_routing_v8.py:281`, `here_routing_v8.py:516`.

### 11. Other business-rule edge cases need baseline coverage

- Splitting a run containing multiple escorted passengers returns only those passengers, omitting non-escorted passengers.
- Hospital detection lowercases addresses but contains mixed-case keywords that cannot match.
- Ingestion unconditionally drops the first row in each cost-centre group and converts subsequent IDs to integers without validating every row.
- Missing coordinates can cause partial passenger routing or failed groups.
- The standalone booking script increments its success count even when booking returns an error or duplicate result.

These are existing behaviours or likely defects. They should not be silently changed as part of the migration.

References: `here_routing_v8.py:135`, `here_routing_v8.py:309`, `here_routing_v8.py:534`, `database/db_conn.py:103`, `book_taxis.py:255`.

### 12. Configuration, data protection, and testing need restructuring

- The scraper requires a local `.env` file at import time and loads it with `override=True`. Railway-injected variables alone will not satisfy that check.
- Settings are scattered across modules; Pydantic Settings is not yet used.
- Routing writes complete booking payloads and tracebacks to local JSON.
- API response bodies, unresolved addresses, and exception text can enter logs. Request exceptions may contain query parameters, including HERE credentials.
- Unresolved addresses and journey identifiers are sent through email.
- The PyInstaller specification bundles `.env` and both data directories.
- No Dockerfile, `.dockerignore`, dependency manifest, or deployment configuration exists.
- `test_get_address.py` invokes the enrichment-to-booking path at module scope; ordinary test collection is unsafe.
- The PostgreSQL test connects on import and catches failures without making the script fail.

References: `get_nwas_data.py:43`, `here_routing_v8.py:765`, `send_email.py:31`, `run_all.spec:12`, `test_get_address.py:56`, `test/test_postgres.py:4`.

## Incremental migration plan

| Stage | Proposed work | Acceptance gate |
|---|---|---|
| 1. Safe execution and baseline | Centralize validated settings; introduce dry-run at every Autocab mutation boundary; remove import-time operational execution; build synthetic fixtures documenting existing rules. | Tests cannot reach live booking services; dry-run performs no creates, amendments, or cancellations. |
| 2. PostgreSQL schema and Alembic | Consolidate the ORM base; model journeys, bookings, membership, attempts, update events, reference rules, and address cache. Add reviewed Alembic revisions. | A disposable PostgreSQL database migrates successfully; constraints and relationships are tested. |
| 3. Date-aware ingestion | Port scraper persistence to ORM operations; handle amendments explicitly; use one London service date throughout; replace daily deletion with scoped selection and updates. | Repeated ingestion is stable; different service dates remain isolated. |
| 4. Remove runtime files | Replace Excel rule loading and SQLite caching with PostgreSQL; replace booking JSON and routing output files with persistent records or in-memory results. | Runtime requires no workbooks, SQLite databases, or local booking logs. |
| 5. Durable booking lifecycle | Commit booking intentions before submission; claim work transactionally; persist outcomes and membership; distinguish failed from uncertain requests; model intentional replacements. | Restart, concurrent-worker, timeout-after-acceptance, and changed-group cases do not blindly resubmit. |
| 6. Preserve routing and update rules | Compute mobility once per final run group; retain HERE sequencing, timings, constraints, notes, and payload structure; correct approved cancellation/rebooking defects. | Synthetic regression cases verify payloads and state transitions. |
| 7. Docker and Railway | Add pinned dependencies, Chromium/driver installation, timezone support, shutdown handling, sanitized logs, and an explicit build-context allowlist. Run migrations with deployment-time private connectivity. | Container starts from a clean build, runs headlessly, and resumes safely after termination. |
| 8. Controlled cutover | Validate in an isolated environment with dry-run; establish reconciliation and rollback procedures; reconcile existing live bookings before enabling the new worker. | No overlap between old and new live workers; existing bookings are accounted for before submission starts. |

### Railway private networking

The application should use the database service's private connection reference, with public database access disabled. Private connectivity and TLS are separate concerns; the current `sslmode=require` does not prove that the connection is private.

The existing Railway configuration was not inspected. The local tunnel connection does not establish how the deployed application will connect.

Source: [Railway PostgreSQL documentation](https://docs.railway.com/databases/postgresql).

### Cutover and existing booking history

Starting PostgreSQL with empty booking history could recreate bookings already made by the Windows application. Cutover must account for existing bookings before live submission is enabled.

That later reconciliation step requires separately authorized handling of the necessary operational records. No such records were accessed during this review.

## Approval boundary

Implementation remains pending approval of the staged plan. The first implementation stage would establish dry-run protection and synthetic regression coverage. Production data access and live booking remain outside the approved scope.
