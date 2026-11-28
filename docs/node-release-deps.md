# Node release dependencies (M3, coverage 11/12)

Each **hermes-node** Git release owns `release/requires.json`:

```json
{"chief_spec":"<full lowercase 40-hex commit>","env_required":["HERMES_INSTALL_ROOT","HERMES_UNIT_PATHS"]}
```

The file is optional: absence preserves the legacy node install/restart path.
A present file must match this schema exactly; unknown keys, unsupported env
names, malformed JSON, oversized files and symlinks HOLD. Core still authorizes
the node SHA; dependencies are declared in that checkout, never supplied as
arbitrary commands, repository paths or service names by the plan.

Under the idle/convergence lease, before either checkout moves, the converger reads
the target's manifest with Git, inspects service settings and snapshots both SHAs
and the spec symbolic ref.
It requires a clean sibling `chief-spec` checkout, fetches `origin/main`, verifies
the pinned commit is reachable from that fetched branch, then checks it out
detached. Fetch failure, absent commits and unrelated history HOLD. An older
reachable pin is allowed for an intentional release downgrade. The existing
`uv pip install --python .venv/bin/python -q -e ../chief-spec/sdk/python -e .`
installs both into the node venv. macOS Git, package builds and plist writes run
with the configured login user's uid/gid and no supplementary groups. Existing
root path checks remain in force on Linux; no privilege or allowlist expansion.

Required service settings must contain an existing absolute install directory
and a nonempty JSON array of existing absolute unit paths. Valid existing values
are retained. Missing values are filled only from deterministic facts:

- macOS: the configured account's `~/.hermes/hermes-agent` and exactly one Hermes
  gateway plist in its `~/Library/LaunchAgents`; patch only the required keys in
  `com.chief.node.plist`. The GUI domain must exist. Only changed plists trigger
  bootout, a bounded wait for removal and bootstrap retries; failures attempt to
  restore and bootstrap the previous plist, including during rollback. A failed
  restore write HOLDs with `node_release:plist_restore_failed`, reports the job
  as loaded/unloaded/unknown and stops without another bootstrap.
- Linux: the loaded `hermes-gateway.service` working directory must contain
  `hermes_cli`; inventory its fragment and drop-ins. Create
  `/etc/systemd/system/chief-node.service.d/90-hermes-release.conf`, daemon-reload,
  and verify the effective settings before restart. Never overwrite an existing
  managed file. EnvironmentFile overrides, UnsetEnvironment, conflicting partial
  inventory, unavailable units and ambiguous layouts HOLD for operator repair.

HOLD records the target/reason, emits a deferred event and restores changed
checkouts/settings without package installation or service restart. After install
begins, failure restores the prior node **and chief-spec** (reattaching its branch
only if it still points at the snapshot; otherwise HOLD), restores changed
settings, reinstalls the old pair and restarts once under the same lease. Only
fresh runtime proof of the restored node SHA reports `rolled_back`; failed proof
reports failure. A HELD chief-spec branch restore can leave node and spec trees at
different versions on disk until the next cycle; no rollback install/restart runs
after that HOLD. Apply-mode snapshots are journaled; the transaction supports the existing
immediate rollback, not recovery after process death. Unrelated service settings
and environment contents are neither journaled nor included in diagnostics.

Roll out Core first, then the converger, then node releases carrying the manifest.
The companion node test should validate its pin and required env names and import
the SDK modules used by that release. macOS system Python 3.9 runs the converger;
the node/spec venv retains its own Python requirement.
