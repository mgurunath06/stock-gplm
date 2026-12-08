# Codex task S66c — review fixes for S66b (Kite WebSocket feed) — 2026-12-08 night

Same owner rules as docs/tasks/S66b-kite-primary.md (no git, protected files untouched, no live services/APPDATA DB).
Tests: tests/test_s66_*.py, tests/test_s66b_*.py, tests/rebuild (explicit filenames; --basetemp .test-tmp\s66c -p no:cacheprovider).
New tests in tests/test_s66c_*.py.

1. **Partial first candle.** In kite_ticker.KiteCandleFeed, the first minute bucket per token after start/connect/reconnect
   is built from an incomplete set of ticks (wrong open, high/low and volume). Do NOT emit it: mark the first bucket per token
   after every (re)connect as partial and drop it at finalisation (cloud/REST will fill that minute). Also the first
   `volume_traded` seen per token after a (re)connect is only a baseline. Test both start and reconnect.
2. **Twisted reactor is not restartable.** KiteTicker(threaded=True) runs the Twisted reactor once per process. Once any
   ticker has called connect() in this process, never create/connect another one. When a fresh ticker would be needed
   (on_noreconnect, a 403/token error after having connected, or the owner logs in after a ticker already started), set a
   `restart_required` flag; run_receiver must then exit cleanly with a distinct non-78 exit code (e.g. 75) so the supervisor
   restarts the receiver process (check supervisor.py restarts on that code; 78 means needs_owner and must stay as is).
   Before the first successful connect in a process (token missing at startup), retrying in-process every 5 min is fine.
   Also exit for restart at the 08:40 session rollover instead of stopping/starting the ticker in-process.
3. **Lock scope.** ReceiverFeedManager.tick holds `self._lock` while `rest_feed.tick` runs (EOD reconcile = ~50 HTTP calls),
   which blocks on_kite_candle (Twisted thread) and on_cloud_line. Run rest_feed.tick outside the lock; keep only the
   buffer flush and status assembly locked. Test with a slow fake rest feed that a Kite candle is appended while it runs.
4. run_receiver poll_seconds default 30 -> 10 so buffered cloud bars are flushed close to the 45 s rule.

Done when all listed tests pass; append "S66c" section to docs/tasks/S66-REPORT.md.
