# Codex task S66d — one canonical minute key (CRITICAL) — 2026-12-08 late night

Same owner rules as S66b (no git, protected files untouched, no live services, no APPDATA database).
Tests: tests/test_s66*_*.py (explicit filenames), tests/test_receiver.py, tests/rebuild; --basetemp .test-tmp\s66d -p no:cacheprovider.

## Bug found live by Claude
All existing bars (cloud stream, old feeder, engine `t` keys, API) use minute_start = "YYYY-MM-DDTHH:MM" (IST, no seconds,
no offset). S66/S66b code writes "YYYY-MM-DDTHH:MM:00+05:30" (receiver._minute_start, kite_live via datetime.isoformat(),
kite_ticker `t`). Result on the live DB: has_bar() missed existing minutes, the EOD reconcile re-added 27,673 minutes that
already existed, a receiver restart replayed the day's cloud file as 20,005 duplicate rows, and api/worker._completed_ema20
crashed ("can't compare offset-naive and offset-aware datetimes"). Claude has removed those rows from the live DB.

## Fix
1. eventlog: add `canonical_minute(value) -> str` returning "YYYY-MM-DDTHH:MM" in IST for a datetime (naive = IST, aware ->
   IST) or any ISO string (with/without seconds/offset/Z). Apply it in `_coerce_bar` (every append path), `has_bar`,
   `present_minutes`, `current_bars` bounds, `record_gap`/bar_gaps keys, and the partial-then-final check.
2. receiver._minute_start, kite_live (wanted/existing/gap keys, reconcile `current` lookup), kite_ticker candle `t` must all
   produce the canonical form. `kite_eod` correction lookup must find the existing current bar of ANY source by canonical key.
3. api/worker and any handler parsing bar times must accept both forms defensively (parse -> naive IST) — no crash on mixed data.
4. Tests: (a) cloud bar "2026-12-08T09:15" then Kite candle for 09:15 with an aware timestamp -> has_bar true, no second row;
   (b) EOD reconcile where Kite values equal the existing stream bar (different source) -> nothing appended, no correction;
   (c) Kite value differs -> exactly one kite_eod correction, previous row non-current; (d) replaying the same cloud lines twice
   appends nothing the second time; (e) every bars.minute_start written in all S66 tests has length 16;
   (f) _completed_ema20 with mixed naive/aware inputs does not raise.

Done when tests pass; append "S66d" to docs/tasks/S66-REPORT.md.
