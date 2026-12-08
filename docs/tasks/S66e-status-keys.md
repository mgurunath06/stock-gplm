# Codex task S66e — process status name collision (observability) — 2026-12-08 late night

Same owner rules as S66b (no git, protected files untouched, no live services, no APPDATA database).
Tests: tests/test_s66*_*.py (explicit filenames), tests/test_receiver.py, tests/rebuild; --basetemp .test-tmp\s66e -p no:cacheprovider.

## Bug (found live)
The supervisor writes each child's lifecycle record (pid, restarts, last_exit_code, state=running) into `process_status`
under the SAME key as the child's own detailed status ("receiver", "engine", "api", "research"). They overwrite each other,
so the receiver's feed fields (source_active, kite_ws, gaps_open, last_bar_at...), the engine cursor and research progress
are invisible in /api/v1/health. With S66's throttle, the child's "running" also compares equal to the supervisor's
"running" and its `updated_at` is refreshed by the supervisor, so the child's own status events are suppressed for good.

## Fix
1. Supervisor lifecycle records go under key `supervisor:<name>` (process_status row + events). Children keep `<name>`.
   Migrate readers: `cli status`, api handlers (health, Today readiness pill, Health page payload), worker, anything that
   reads process_status by name. `/api/v1/health` returns per process: `{lifecycle: <supervisor record>, detail: <child record>}`
   plus the receiver feed fields flattened for the UI.
2. Throttle in `set_process_status`: keep the "last journaled at" per process separately (column or in-memory per EventLog),
   compare state only against that process's own previous payload; never against a row another writer touched.
3. Tests: supervisor + child writing the same process name -> both visible in health; child heartbeat events still journal
   once per 60 s while the supervisor writes every few seconds; state change journals immediately.

Done when tests pass; append "S66e" to docs/tasks/S66-REPORT.md.
