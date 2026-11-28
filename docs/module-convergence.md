# Bootstrap module convergence (Tier 1 / M3)

Class 0 means idempotent, no prompts, and no restart of user work. Opt in with
exact `# converge: auto` in leading comments; otherwise **attended**. Move
existing selection gates into `module_selected`
in `lib/common.sh`, called by both the module and convergence. Unknown modules
fail closed. Recheck safety when changing an auto module.

| Initial classification | Reason |
| --- | --- |
| **Auto: N0-fleet-update-tools** | Compares definitions, locks before reload, leaves unchanged agents alone; never starts/restarts the tools service or CLIs. Timer catch-up uses Tier 2's idle checks. User LaunchAgent on macOS; root required on Linux. |
| Attended: M9-fleet-update-easy | Takes Tier 1's own lock and can unload its running LaunchAgent. |
| Attended: 94-chief-fleet-convergence | Privileged trust/containment changes. Mac modules needing root remain attended. |
| Attended: 30-shell | Package installs and shell changes; snippet refresh stays separate. |
| Attended: all others | Restarts, credentials/config, builds, or unverified failure handling. |

**Trigger.** After a bootstrap fast-forward, scan committed modules in filename
order. Auto modules run when their SHA-256 differs from the last applied hash.
Missing state waits for the next observed fast-forward;
helper/asset changes alone do not retrigger applied modules. Held, absent or
mismatched checkouts cannot run modules. Tracked, untracked or ignored local
changes hold execution because modules execute checkout helpers.

Modules retain Tier 1's user/HOME and bootstrap preferences from
`~/.hermes-bootstrap.conf`. The shared predicate honours tier, role and skip keys
before execution; rejection reports `skipped:not_selected`, without a
failure latch. `HERMES_NONINTERACTIVE=1`, no terminal/stdin, and a ten-minute
process-group timeout apply. The `sudo` wrapper uses `-n` on Linux and refuses
macOS calls by convention; this is not a sandbox. Runner: inside `main()`; runtimes: Bash 3.2 and Python 3.9.

**Host controls.** `~/.config/fleet-update/modules-attended` holds **all** module
execution as `held:host_attended`, including busy retries and preserved-safe N0.
Create it in Tier 1's HOME on **h-do1 during attended rollout**, before
convergence runs. Installers never create it. Repository updates
and snippet refresh continue.

`~/.config/fleet-update/preserve-hermes-config` protects Hermes config. Modules
skip unless also declaring `# converge-preserved: auto`; only N0 qualifies,
touching updater helper/schedule/state. Linux N0 requires explicit
`FLEET_TOOLS_USER` in the environment or root's bootstrap preferences, even for
`root`. Cross-user home operations retain `runuser`; Tier 1 never switches HOME
or reads that user's config. macOS ignores this variable.

**State and reporting.** Under Tier 1's lock, atomic
`~/.local/state/fleet-update-easy/modules.json` records applied/attempted hashes,
result and exit code before/after launch. Failure, timeout or interruption stays
latched until module content changes. N0 lock timeout or active Tier 2 returns
75: `held:busy`, retried once on the **next run**, without requiring a repository
move or looping within a run. Invalid target-user setup remains a failure.
To clear a real latch, while Tier 1 is idle run this one command (clears all module
history; eligible modules reapply on the next observed bootstrap fast-forward):

```sh
rm -f "$HOME/.local/state/fleet-update-easy/modules.json"
```

Malformed state holds. The `bootstrap-modules` row in stdout,
`status.json` and log reports outcomes; module output is discarded. Holds exit 0;
runner errors exit 1. `--dry-run` previews pre-merge bytes without execution,
sourcing preferences, locks or writes.
