# Hermes v0.23 + herdr 0.9.5: what breaks tab/session restore, and the fixes

Tested 2026-11-22 on h-mini (live install upgraded, guinea pig) and side-by-side on h-mini2 (`~/hermes-trial`).
Evidence on h-mini: `~/hermes-backups/` (pre-upgrade backup `pre-v023-home/`, `state.db.pre-v023`,
`upgrade.log`, `herdr-update.log`, `crash-121727/`).

## Breaks (with v0.23 as installed)

| # | What breaks | Why |
|---|---|---|
| 1 | herdr never detects Hermes (`agent start` times out at 90 s, no status dot) | v0.23 launcher runs `python3 -I -c <inline>`; herdr matches `…/bin/hermes` in argv |
| 2 | herdr never learns a tab's session id | v0.23 runs every chat inside ONE shared gateway; herdr's plugin reads `HERDR_PANE_ID` from the gateway's own env, which never has it |
| 2b | after a resume in another tab the plugin names the OLD tab | v0.23 freezes a chat's client env at creation (`agent/session_client_env.py`), so per-turn reports name the creating tab; v0.21-era chats carry no client env at all |
| 3 | hmw restore + ledger lose track of sessions | they map tab→session via `runtime/active_sessions.json` leases held by per-tab `tui_gateway.entry`; v0.23 has neither. Session ids also change shape: `local-<64 hex>` (ledger `SID_RE` only accepts `YYYYMMDD_HHMMSS_xxxxxx`) |
| 4 | `hermes-pane` label lookup finds nothing | sessions are stored with source `tui`/`local`, never `pane:<LABEL>` — already true on v0.21 TUI Macs (pre-upgrade backup shows `tui`), so this was silently relying on `HMW_RESUME_ID` |
| 5 | installer leaves old gateway/dashboard running old code | run `hermes gateway start && hermes gateway restart`, kickstart `com.hermes.dashboard-server` |

## Fixes (prototyped on h-mini; `contrib/v023/v023-herdr-live-fixes.sh`, reversible with `revert`)

1. **Launcher** — `~/.local/bin/hermes` regenerated as a python FILE named `hermes` with the official launcher's
   body, so herdr recognises it. The same file reports `--resume <id>` to herdr (`herdr pane report-agent-session`)
   because only the resuming tab knows its own pane. Must be regenerated after every `hermes update`.
2. **Plugin** — profile `terminal.client_env_passthrough: [HERDR_ENV, HERDR_PANE_ID, …]`; herdr plugin reads them via
   `agent.session_client_env.session_env` and passes the socket env to its `herdr` call; per-turn re-report
   (`pre_llm_call`) disabled (2b). New chats report at `on_session_start`; resumes via fix 1.
3. **hmw/ledger (to build, reviewed)** — on v0.23 hosts take the tab→session map from herdr's `agent_session`
   (now trustworthy) instead of leases; accept `local-[0-9a-f]{64}`; stand down when herdr 0.9.5 already resumed
   the tab (it does, see results); clear a session's label from the tab it left.
4. **hermes-pane (to build, reviewed)** — resolve the tab's last session from `herdr pane get $HERDR_PANE_ID`
   (`agent_session.value`) before the label lookup.

## Results on h-mini (live, after fixes 1–2, herdr 0.9.5)

- `herdr update --handoff` 0.9.3→0.9.5: running chats kept (same PIDs); sha256 fb77c223… = release asset.
- v0.23 resumes v0.21 sessions (H1 recalled the Oct-28 chime test; H2 its last question).
- agent detected in 3–4 s; herdr knows each tab's session (new chats and resumes, incl. cross-tab resume).
- gateway restart under live TUIs: chats continue.
- **hard kill of the ws herdr server: herdr 0.9.5 itself resumed H1 and H2 into the right tabs within 15 s.**
- Gap: one chat attached in two tabs is restored into only one (the stale-label tab won).
- First v0.23 launch shows a telemetry prompt; default "No thanks" (`shared_metrics.enabled: false`).
- Installer warns 12 non-default profiles are not served by the gateway (shared TELEGRAM_BOT_TOKEN); same as before
  (only one gateway ran on v0.21). Decision needed before relying on profile bots.

## Bug 5: approval answers stall behind a slow RPC (h-do1, v0.23.5, 2026-11-29)

Symptom: in the DOCSEND tab an exec-approval dialog accepted ↑/↓ but Enter did nothing; the TUI printed
"Hermes did not answer within 120s" three times; after 300 s the approval timed out and counted as a deny.
A message queued in the same tab stayed `unconfirmed · Alt+K retry` (`~/.hermes/tui-pending-inputs/3a03453f….json`).

Timeline (`~/.hermes/logs/gateway.log`, `agent.log`):
- 19:30:31 `Exec approval text prompt send (success=True …)`; 19:30:32 `Approval prompt handed to gateway notifier`.
- 19:30–19:35 `hermes_state: read pool at capacity (8) … waits behind every in-flight write` every minute;
  19:36:33 `in-process writer mutex unavailable within write patience`.
- 19:35:32 `Approval wait ended (state=timeout, resolved=False, choice=None)`.

Cause (code):
- `tui_gateway/ws.py:96-99`: RPCs on one WS connection dispatch **one at a time in arrival order**.
- `ws.py:119`: only `clarify.lock` / response frames bypass that lane (`_WS_ANSWER_METHODS`). `approval.respond`
  is not exempt, so it waits behind whatever handler is running on that connection.
- `server.py:174` states the intent ("slow handlers … would leave approval.respond and session.interrupt unread"),
  but that protection exists only on the stdio path (`_LONG_HANDLERS` thread pool), not the WS serial lane.
- The blocking handler was most likely state.db-bound (one shared gateway serves ~35 TUIs on h-do1); not proven
  which method.
- `ui-tui/src/app/useApprovalAnswers.ts`: the shared-control answer is `rpc('approval.respond').then(r => r && settle())`;
  a timed-out RPC leaves the dialog up with no per-prompt error, so the user keeps pressing Enter.

Workaround: none from the keyboard (number quick-picks use the same RPC). Quit and resume the tab to reconnect.
Upstream draft: `docs/upstream-drafts/hermes-approval-respond-serial-lane.md` (not posted).
