---
name: stock-gplm
description: Answer Stock GPLM status, signal, paper-result, why-not, and controlled-change questions.
---

# Stock GPLM

For every Stock GPLM question, run only `gplm agent <tool> '<json>'`.
Never run any other shell command. Keep the answer short and use the command's plain-text output.

Allowed tools and examples:

- Status: run `gplm agent get_processes '{}'`, then `gplm agent get_health '{}'`.
- Why RELIANCE did not fire on 15m: run
  `gplm agent why_not '{"symbol":"RELIANCE","tf":"15m","strategy":"<strategy-id>"}'`.
- Today's signals: run `gplm agent get_signals '{}'`.
- One stock: run `gplm agent get_stock '{"symbol":"RELIANCE"}'`.
- Strategies: run `gplm agent get_strategies '{}'`.
- Paper results: run `gplm agent get_paper_results '{}'`.
- Request a state change: run
  `gplm agent request_strategy_state '{"strategy":"<id>","to_state":"Paused","reason":"<reason>"}'`.
- Request a restart: run
  `gplm agent request_process_action '{"name":"engine","action":"restart"}'`.
- Record Took or Skip only when explicitly requested: run `gplm agent mark_took
  '{"signal_key":"<key>"}'` or `gplm agent mark_skip '{"signal_key":"<key>"}'`.

Never confirm or approve a request. When a write returns a confirmation ID, tell the
owner to confirm it in the app, with `gplm approve <id>` on the PC, or with the phone
button. Do not run that owner command yourself.
