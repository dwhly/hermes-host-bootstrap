# [Bug] TUI approval answers (approval.respond) queue behind slow RPCs on the WS serial lane; Enter does nothing and the approval times out as deny

**Version:** Hermes Agent v0.23.5 (2026.9.24, stable), Linux, shared gateway serving many TUI panes.

## What happens
An exec-approval dialog appears in the TUI. ↑/↓ move the selection, but Enter (and 1–5 quick picks) have no effect.
The TUI shows `Hermes did not answer within 120s` per attempt. After the approval timeout (300 s) the gateway logs
`Approval wait ended (state=timeout, resolved=False, choice=None)` and the command is denied. A message typed in
the same pane meanwhile stays `unconfirmed`.

## Why (from the source)
- `tui_gateway/ws.py` (around lines 96–119): RPCs on one WebSocket connection run one at a time in arrival order;
  only `clarify.lock` and response frames (`_WS_ANSWER_METHODS`) bypass the lane.
- `approval.respond` is not in that set, so it waits behind any slow handler already running on the connection.
- `tui_gateway/server.py` (comment above `_LONG_HANDLERS`) says slow handlers must not leave `approval.respond`
  and `session.interrupt` unread — that guarantee holds on stdio but not on the WS lane.
- In our case the gateway log showed sustained `hermes_state: read pool at capacity (8)` and
  `writer mutex unavailable within write patience` during the window, so a state.db-bound handler was likely ahead.

## Expected
Answers to open prompts (`approval.respond`, and arguably `session.interrupt`) settle immediately, like
`clarify.lock`, regardless of other in-flight RPCs on the connection. If an answer RPC times out, the dialog
should say so instead of silently staying open.

## Suggested fix
Add `approval.respond` (and `session.interrupt`) to `_WS_ANSWER_METHODS` or an equivalent bypass lane; they only
touch in-memory approval state under `tools.approval._lock`. In `ui-tui/src/app/useApprovalAnswers.ts`, surface a
failed/timed-out `approval.respond` in the prompt.

## Logs (redacted)
```
19:30:31 gateway.run: Exec approval text prompt send (success=True, outcome=sent, request_id=2b37…)
19:30:32 tools.approval: Approval prompt handed to gateway notifier (request_id=2b37…, surface=gateway)
19:31:41 hermes_state: read pool at capacity (8) … waits behind every in-flight write (1106 more reads …)
19:35:32 tools.approval: Approval wait ended (state=timeout, resolved=False, choice=None, request_id=2b37…)
```
