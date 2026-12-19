# Host-side Hermes upgrades

`scripts/fleet-hermes-upgrade "$TARGET" --dry-run` prints a read-only plan for the
current host. Remove `--dry-run` to queue a detached upgrade. It never connects to
other fleet hosts. Run as the account that owns Hermes and its herdr session.
Set `TARGET` to an explicitly reviewed stable release tag. The historical v0.23.5
rollout below is provenance, not a claim about the current release. Dry runs query
upstream tag refs and show the resolved SHA; they do not download or install code.

```sh
scripts/fleet-hermes-upgrade "$TARGET" --dry-run
scripts/fleet-hermes-upgrade "$TARGET"
scripts/fleet-hermes-upgrade "$TARGET" --tabs-only
```

The submitting command reports the worker's `status.json` and `run.log` under
`~/.local/state/fleet-hermes-upgrade/<run>/`. Submission success means **queued**;
wait for `state: complete` in that file. A failed worker exits nonzero and writes
`state: failed`, its reason, and the panes already resumed. Linux uses a systemd
user unit with `KillMode=process`; macOS uses a one-shot launchd job in the user's
GUI domain with `AbandonProcessGroup=true`. Both survive terminating the invoking
agent's pane. The worker holds a per-user advisory lock and rechecks preflight
after acquiring it and after the backup. Detached work requires a running user service manager.
The macOS worker writes terminal status before unloading its launchd job at exit.

`--attended` acknowledges `~/.config/fleet-update/modules-attended`.
`~/.config/fleet-update/preserve-hermes-config` always refuses. Both gates apply to
dry runs and `--tabs-only`, and run before any external command or filesystem
write. The worker checks them again before installation.

The installer checkout must be clean, have an official NousResearch origin, and
have HEAD reachable from cached `origin` remote-tracking refs, or be an exact stable
tag verified by a read-only `ls-remote` against upstream (for releases cut off main).
Dirty/staged/
untracked files, assume-unchanged or skip-worktree flags, fork origins, and local
commits are refused as `LOCAL BUILD`. A locally created tag does not establish
upstream membership. Missing ancestry/tag evidence also refuses; refresh/review the
checkout separately. There is no force flag for local builds, including h-mini2
and h-air2. The original h-do1 script accepted dirty patches; this tool deliberately
implements the stricter rollout requirement.
Git `url.*` configuration is refused before remote queries so an `insteadOf`
rewrite cannot redirect the official URL. The resolved target SHA is checked again
under the worker lock and after backup.

Preflight never invokes Hermes, including `--version`: even its launcher can
repair files. Install discovery follows `~/.local/bin/hermes`, understands the
official/Python launcher's `sys.path.insert`, and otherwise checks
`$HERMES_HOME/hermes-agent` (the normal macOS location) and
`/usr/local/lib/hermes-agent`. Ambiguous installations require
`HERMES_INSTALL_DIR`. `HERMES_HOME` defaults to `~/.hermes` and must already contain
`state.db`. The installer always receives these existing paths explicitly.

The full run performs these steps:

1. Create a private backup under `~/hermes-backups/fleet-hermes-<run>/`: SQLite's
   online backup with integrity check, home rsync, complete install copy, and
   launcher/config/plugin/shell-rc/gateway-definition snapshots (including symlink
   targets). Rsync failures or
   empty copies stop the run. Home excludes top-level `hermes-agent`, `tools`, `installs`,
   `cache`, `image_cache`, `audio_cache`, and `state.db*`, plus sockets matching
   `*.sock` at any depth; a custom nested
   install is excluded too. The online DB snapshot is separate from the home copy.
   Nested skill/plugin directories with those names are retained. The complete
   `plugins/herdr-agent-state/` directory is snapshotted for rollback.
2. Download `scripts/install.sh` from the resolved commit via official GitHub HTTPS,
   and run it with `--channel stable --commit <SHA> --dir <existing install>
   --hermes-home <existing home> --skip-setup --skip-browser --non-interactive`.
   Verify HEAD equals that SHA. This pins the requested release even if stable has
   advanced. Tag resolution and installer download failures stop before installation
   is marked modified, so they do not trigger rollback or service restarts.
3. Apply the reviewed v0.23 compatibility approach: generate a Python file named
   `hermes` from the official launcher's body, report resumes from the resuming
   pane, pass the chat's `HERDR_*` environment into the plugin, and disable its
   per-turn report of the frozen creating-pane environment. Strict patch anchors
   fail closed if upstream changes. Disable the first-launch telemetry picker.
4. Restart the Linux **user** gateway, then the user dashboard if loaded (otherwise
   the system dashboard, as on h-do1). On macOS, run gateway `start` to refresh its
   launchd definition, then `restart`, and kickstart `com.hermes.dashboard-server`.
   Check gateway status for runtime incompatibility. Linux system dashboard access
   must already be permitted; the tool never invokes sudo.
5. Run one real `chat -q` smoke test asking for two random fragments to be
   concatenated. The expected reply never occurs in the prompt. Inspect the whole
   output for that reply and require exit zero. Child output is captured
   privately in memory and never copied to progress logs, including on failure.
6. Resume one idle canary, then other idle tabs, then the invoking pane last. Use
   `<HERDR_SESSION or ws>.ledger.json` under `$HMW_STATE_DIR` or `$HERMES_HOME/hmw`.
   Accept lease and verified-herdr ledger IDs (including kept IDs), never substitute
   raw herdr `agent_session` parents. Include lost TUIs whose panes remain at a
   shell. Refresh ledger IDs before moving each tab and follow unambiguous database
   compression continuations. Missing, conflicting, or unverified IDs refuse.
   Retry a torn ledger read up to three times. After preflight, new unledgered panes
   are outside the submitted set and do not block the original tabs. An ambiguous
   canary continuation is left untouched while another candidate is tried.
7. Recheck idle state, send SIGTERM only to a recognised Hermes foreground process
   group distinct from the shell PID, wait for the shell, and use `pane run` with
   `NO_TMUX=1`, the existing home, and the exact SID. Unset stale `HERMES_TUI_DIR`.
   Never type `/exit`. Require a visible `ready │` line, an active foreground, and
   herdr reporting the expected session. Busy or unknown panes are never forced.

The default idle deadline is 45 minutes, including for the invoking pane. Busy
panes left at that deadline make the result incomplete/nonzero. Operational timeout
overrides (seconds, positive and at most 86400) are `FLEET_HERMES_IDLE_TIMEOUT`,
`FLEET_HERMES_READY_TIMEOUT` (default 120), and `FLEET_HERMES_POLL_INTERVAL` (default
5). `HERDR_PANE_ID` identifies the invoking pane; if supplied, it must be in the
verified ledger. A single-pane host uses that pane as its canary and last pane.
During the remaining rollout, a closed or failed pane is recorded without stranding
the other panes. A pane that becomes busy before termination is retried within the
idle deadline, including the invoking pane.

Installer, compatibility, service, smoke, or canary failure restores the install,
launcher, and snapshotted configuration/rc files, restarts services on the restored
code, and resumes a moved canary on its saved SID. Other tabs are untouched. The
live database is retained so concurrent conversations are not rewound. The online
DB and home snapshots remain available for attended recovery if a schema change
prevents the old version from reading new state. A failed restore is reported as
`rollback incomplete`; the backup manifest records original paths and presence.
Once the canary passes, a later tab failure reports a partial rollout rather than
reverting the code underneath already resumed tabs.

`--tabs-only` requires HEAD to equal the requested tag's verified upstream SHA;
it does not require a local tag. It skips
backups, installation, compatibility changes, and service restarts; it smoke-tests
and resumes tabs using the same gates. It does not claim to revert an earlier
installation. Use it to finish an interrupted rollout after reviewing the result.

Backups are never pruned automatically. Each full install copy includes its venv
and node_modules and can consume substantial disk space. Before each run, review
free space and existing `~/hermes-backups/fleet-hermes-*` snapshots. Retain the
snapshots needed for recovery; deleting older backups is an attended operator
decision outside this tool's authority.

Other processes using the install's venv (board/preview services, for example) are
outside this tool's restart scope. The official installer can enable linger and
modify shell startup files; rc files are snapshotted, while linger is not undone.
No herdr binary is downloaded or upgraded by this tool. Rollout ordering and
attended recovery decisions remain with the fleet operator.

Before activation, the operator still needs to verify on Linux and macOS canaries:
the foreground names reported by herdr (the gate currently requires `hermes`, and
Python shims may report `python3.x` or `Python`); the target installer's flags and
six-token launcher layout; a clean stock checkout including ignored runtime files;
and ledger `local-<64hex>` IDs present in `state.db.sessions`. Verify gateway and
dashboard units and restart permissions, a logged-in GUI domain for macOS launchd,
and smoke credentials loaded from the existing home/config. Detached jobs receive
only the explicit environment whitelist, without shell provider keys, `LANG`,
`TERM`, or `SSH_AUTH_SOCK`. Verify the macos-14/Python 3.9 CI job as well. Offline
fakes cannot establish these host contracts. Installer tag fetching is no longer
required for `--tabs-only` recovery.

Implementation provenance: `/root/hermes-backups/v023-do1.sh` and its log
(`v0.21.5 → v0.23.5`, 23 resumed tabs); the `origin/agent/hmw-ledger` branch's
`contrib/v023/v023-herdr-live-fixes.sh` and `docs/v023-herdr-findings.md`; and the
fleet upgrade skill's “h-do1 live upgrade” lessons. The first h-do1 run falsely
failed because it inspected only the smoke output tail; `/exit` then failed to
stop the canary. Whole-output matching and process-group termination address both.

Offline tests: `python3 -m pytest -q tests/test_fleet_hermes_upgrade.py`.
Shell validation: `shellcheck scripts/fleet-hermes-upgrade` and
`bash -n scripts/fleet-hermes-upgrade`. Host code uses Bash 3.2 and Python 3.9
features only. Linux/macOS orchestration is tested with fake service managers;
the tests never restart services or execute the host's Hermes installation.
