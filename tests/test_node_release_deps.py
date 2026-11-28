"""Local git repositories and service-manager fixtures; never control host services."""
from __future__ import annotations

import json
import os
import pathlib
import plistlib
import subprocess
from types import SimpleNamespace

import pytest

from hermes_converger import core, release_deps as deps, unit_env
from test_converger import fresh_idle_snapshot, make_plan, verify


REAL_RUN = subprocess.run


def git(path, *args):
    return REAL_RUN(["/usr/bin/git", *args], cwd=str(path), check=True, text=True,
                    capture_output=True, env={"PATH": "/usr/bin:/bin", "HOME": str(path),
                                              "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}).stdout.strip()


def repository(path):
    path.mkdir(parents=True)
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Fixture")
    git(path, "config", "user.email", "fixture@example.invalid")


def commit(path, name, value):
    file = path / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(value)
    git(path, "add", name)
    git(path, "commit", "-m", "fixture")
    return git(path, "rev-parse", "HEAD")


def systemd_quote(value):
    # systemd 255 shell_maybe_quote(..., 0), used by systemctl show for strv.
    # Literal captures below independently test the parser against that renderer.
    if not any(c.isspace() or c in '\\"`$*?[]\'()<>|&;!' for c in value):
        return value
    return '"' + ''.join(('\\' + c) if c in '\\"`$' else c for c in value) + '"'


@pytest.fixture(params=[False, True], ids=["linux", "macos"])
def host(tmp_path, monkeypatch, request):
    h = SimpleNamespace(macos=request.param, root=tmp_path, calls=[], events=[], proofs=[], installs=[], fail_install=False)
    h.home = tmp_path / "home"
    h.code = h.home / "code/chief"
    h.spec = h.code / "chief-spec"
    h.node = h.code / "hermes-node"
    h.origin = tmp_path / "origin"
    repository(h.origin)
    h.spec_old = commit(h.origin, "sdk/python/spec.py", "old\n")
    h.spec_new = commit(h.origin, "sdk/python/spec.py", "new\n")
    h.code.mkdir(parents=True)
    git(h.code, "clone", str(h.origin), "chief-spec")
    git(h.spec, "checkout", "--detach", h.spec_old)
    repository(h.node)
    h.node_old = commit(h.node, "node.py", "old\n")
    h.manifest = {"chief_spec": h.spec_new, "env_required": sorted(deps.ENV_KEYS)}
    h.node_new = commit(h.node, "release/requires.json", json.dumps(h.manifest))
    git(h.node, "checkout", "--detach", h.node_old)
    h.install = h.home / ".hermes/hermes-agent"
    (h.install / "hermes_cli").mkdir(parents=True)
    h.agents = h.home / "Library/LaunchAgents"
    h.agents.mkdir(parents=True)
    h.plist = h.agents / "com.chief.node.plist"
    h.plist.write_bytes(plistlib.dumps({"Label": "com.chief.node", "EnvironmentVariables": {"KEEP": "yes"},
                                      "ProgramArguments": ["node"]}))
    h.gateway_plist = h.agents / "ai.hermes.gateway.plist"
    h.gateway_plist.write_bytes(plistlib.dumps({"Label": "ai.hermes.gateway"}))
    h.gateway_unit = tmp_path / "hermes-gateway.service"
    h.gateway_unit.write_text("[Service]\n")
    h.dropin = tmp_path / "systemd/chief-node.service.d/90-hermes-release.conf"
    h.dropin.parent.parent.mkdir()
    h.current_env = {}
    h.node_props = {"LoadState": "loaded", "EnvironmentFiles": "", "UnsetEnvironment": ""}
    h.gateway_props = {"LoadState": "loaded", "WorkingDirectory": str(h.install),
                       "FragmentPath": str(h.gateway_unit), "DropInPaths": ""}
    h.launchd_loaded = True
    h.bootout_codes, h.print_codes, h.bootstrap_codes = [], [], []
    h.bootstrap_envs, h.sleeps = [], []
    h.clock = 0
    def sleep(seconds):
        h.sleeps.append(seconds)
        h.clock += seconds
    monkeypatch.setattr(deps, "time", SimpleNamespace(monotonic=lambda: h.clock, sleep=sleep))
    monkeypatch.setattr(core, "IS_MACOS", h.macos)
    monkeypatch.setattr(core, "_resolve_tool", lambda name: "/usr/bin/git" if name == "git" else name)
    monkeypatch.setattr(core, "_git_fetch_env", lambda: {})
    monkeypatch.setattr(core, "trusted_path", lambda *a, **k: None)
    monkeypatch.setattr(core, "_launchd_target", lambda *a: "gui/502/com.chief.node")
    monkeypatch.setattr(deps, "DROP_IN", h.dropin)
    monkeypatch.setenv("CHIEF_CODE_ROOT", str(h.code))
    monkeypatch.setenv("CHIEF_RUNTIME_USER", "fixture" if h.macos else "root")
    monkeypatch.delenv("CHIEF_NODE_ID", raising=False)
    monkeypatch.setattr(core.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=502 if h.macos else 0,
                                                                         pw_gid=20, pw_dir=str(h.home)))
    monkeypatch.setattr(core.shutil, "which", lambda *a, **k: "uv")
    h.state = core.LocalState(tmp_path / "state")
    h.ops = core.HostOps(h.state, SimpleNamespace(emit=lambda event: h.events.append(event)))

    def launchctl(cmd):
        code = 0
        if cmd[1] == "bootout":
            code = h.bootout_codes.pop(0) if h.bootout_codes else 0
            if code == 0:
                h.launchd_loaded = False
        elif cmd[1] == "print" and cmd[-1].endswith("/com.chief.node"):
            code = h.print_codes.pop(0) if h.print_codes else (0 if h.launchd_loaded else 113)
        elif cmd[1] == "bootstrap":
            h.bootstrap_envs.append(plistlib.loads(h.plist.read_bytes())["EnvironmentVariables"])
            code = h.bootstrap_codes.pop(0) if h.bootstrap_codes else 0
            if code == 0:
                h.launchd_loaded = True
        if isinstance(code, Exception):
            raise code
        return SimpleNamespace(returncode=code, stdout="", stderr="")

    def command(cmd, **kwargs):
        h.calls.append(cmd)
        if cmd[0] == "launchctl":
            return launchctl(cmd)
        if cmd[0] == "systemctl" and cmd[1] == "show":
            if cmd[2] == "chief-node.service":
                env = dict(h.current_env)
                if h.dropin.exists():
                    for line in h.dropin.read_text().splitlines():
                        if line.startswith("Environment="):
                            item = json.loads(line.split("=", 1)[1]).replace("%%", "%")
                            key, value = item.split("=", 1)
                            env[key] = value
                props = {**h.node_props, "Environment": " ".join(systemd_quote(k + "=" + v) for k, v in env.items())}
            else:
                props = h.gateway_props
            return SimpleNamespace(returncode=0, stdout="\n".join(k + "=" + v for k, v in props.items()))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    h.command = command
    monkeypatch.setattr(core.subprocess, "run", command)

    def artifact(cmd, cwd, **kwargs):
        if cmd[0] == "/usr/bin/git":
            h.calls.append(cmd)
            kwargs["env"] = {"PATH": "/usr/bin:/bin", "HOME": str(h.home),
                             "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
            return REAL_RUN(cmd, cwd=cwd, **kwargs)
        h.calls.append(cmd)
        if cmd[0] == "launchctl":
            return launchctl(cmd)
        elif "unit_env.py" in " ".join(cmd):
            unit_env.patch_plist(pathlib.Path(cmd[-1]), json.loads(kwargs["input"]))
        elif cmd[0] == "uv":
            h.installs.append((git(h.node, "rev-parse", "HEAD"), git(h.spec, "rev-parse", "HEAD")))
            if h.fail_install:
                h.fail_install = False
                raise RuntimeError("fixture install failed")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    h.artifact = artifact
    monkeypatch.setattr(h.ops, "run_artifact", artifact)

    def proof(plan, *args):
        h.proofs.append(plan.raw["target_ref"])
        return {"loaded_ref": plan.raw["target_ref"]}
    monkeypatch.setattr(h.ops, "poll_runtime_ack", proof)
    h.plan = verify(make_plan(target_ref=h.node_new))
    return h


def execute(h):
    return core.execute_plan(h.plan, h.ops, fresh_idle_snapshot())


def reason(h):
    return h.events[-1]["data"].get("reason")


def stopped_before_install(h):
    assert not h.installs
    assert not any(cmd[0] in {"launchctl", "systemctl"} and cmd[1] in {"restart", "kickstart", "bootout", "bootstrap"}
                   for cmd in h.calls)
    assert git(h.node, "rev-parse", "HEAD") == h.node_old
    assert git(h.spec, "rev-parse", "HEAD") == h.spec_old


def test_release_updates_spec_service_and_installs_before_restart(host):
    h = host
    assert execute(h) == "applied"
    assert h.installs == [(h.node_new, h.spec_new)]
    assert h.proofs == [h.node_new]
    if h.macos:
        env = plistlib.loads(h.plist.read_bytes())["EnvironmentVariables"]
        assert env["KEEP"] == "yes"
        assert env["HERMES_INSTALL_ROOT"] == str(h.install)
        assert json.loads(env["HERMES_UNIT_PATHS"]) == [str(h.gateway_plist)]
        assert [cmd[1] for cmd in h.calls if cmd[0] == "launchctl"] == ["print", "bootout", "print", "bootstrap", "print", "kickstart"]
    else:
        assert h.dropin.exists()
        assert h.calls.index(["systemctl", "daemon-reload"]) < h.calls.index(["systemctl", "restart", "chief-node.service"])
    assert any(cmd[1:3] == ["merge-base", "--is-ancestor"] for cmd in h.calls)
    first_checkout = next(i for i, cmd in enumerate(h.calls) if cmd[1] == "checkout")
    assert next(i for i, cmd in enumerate(h.calls) if cmd[1] == "merge-base") < first_checkout
    assert ["/usr/bin/git", "show", h.node_new + ":release/requires.json"] in h.calls


def test_missing_manifest_retains_legacy_install_and_restart(host):
    h = host
    h.plan = verify(make_plan(target_ref=h.node_old))
    assert execute(h) == "applied"
    assert h.installs == [(h.node_old, h.spec_old)]
    assert h.ops.node_release is None
    assert not h.dropin.exists()
    assert not any(cmd[1:3] == ["fetch", "origin"] for cmd in h.calls)


def test_legacy_unborn_head_is_nonfatal(host):
    h = host
    git(h.node, "checkout", "--orphan", "unborn")
    git(h.node, "rm", "-rf", ".")
    h.plan = verify(make_plan(target_ref=h.node_old))
    assert execute(h) == "applied"
    assert h.ops.node_release is None


@pytest.mark.parametrize("failure", ["install", "restart", "proof"])
def test_failed_release_restores_both_repos_and_environment_once(host, monkeypatch, failure):
    h = host
    if failure == "install":
        h.fail_install = True
    elif failure == "restart":
        original = h.ops.restart_units
        def restart(plan):
            h.ops.restart_units = original
            raise RuntimeError("fixture restart failed")
        monkeypatch.setattr(h.ops, "restart_units", restart)
    else:
        monkeypatch.setattr(h.ops, "poll_runtime_ack", lambda plan, *a: None if plan.raw["target_ref"] == h.node_new
                            else {"loaded_ref": h.node_old})
    assert execute(h) == "rolled_back"
    assert h.installs == [(h.node_new, h.spec_new), (h.node_old, h.spec_old)]
    assert git(h.node, "rev-parse", "HEAD") == h.node_old
    assert git(h.spec, "rev-parse", "HEAD") == h.spec_old
    assert plistlib.loads(h.plist.read_bytes())["EnvironmentVariables"] == {"KEEP": "yes"}
    assert not h.dropin.exists()
    before = len(h.calls)
    assert not core.attempt_rollback_once(h.plan, h.ops)
    assert len(h.calls) == before
    assert h.state.load_watermarks()["h-do1"]["hermes-node"]["applied"] is False


def test_rollback_restores_attached_spec_branch(host):
    h = host
    git(h.spec, "branch", "-f", "main", h.spec_old)
    git(h.spec, "checkout", "main")
    h.fail_install = True
    assert execute(h) == "rolled_back"
    assert git(h.spec, "symbolic-ref", "HEAD") == "refs/heads/main"
    assert git(h.spec, "rev-parse", "HEAD") == h.spec_old


@pytest.mark.parametrize("change", ["moved", "deleted"])
def test_rollback_holds_without_forcing_changed_spec_branch(host, monkeypatch, change):
    h = host
    git(h.spec, "branch", "previous", h.spec_old)
    git(h.spec, "checkout", "previous")
    install = h.ops.install_restart_required
    def move_branch(plan):
        install(plan)
        if change == "moved":
            git(h.spec, "update-ref", "refs/heads/previous", h.spec_new)
        else:
            git(h.spec, "update-ref", "-d", "refs/heads/previous")
        raise RuntimeError("fixture install failed after concurrent branch change")
    monkeypatch.setattr(h.ops, "install_restart_required", move_branch)
    assert execute(h) == "deferred"
    assert reason(h) == "node_release:chief_spec_branch_changed_during_release"
    assert git(h.spec, "rev-parse", "HEAD") == h.spec_new
    assert git(h.node, "rev-parse", "HEAD") == h.node_old
    assert not h.dropin.exists()
    assert plistlib.loads(h.plist.read_bytes())["EnvironmentVariables"] == {"KEEP": "yes"}
    if change == "moved":
        assert git(h.spec, "rev-parse", "refs/heads/previous") == h.spec_new
    else:
        assert "refs/heads/previous" not in git(h.spec, "for-each-ref", "--format=%(refname)")
    assert len(h.installs) == 1
    assert not any(cmd[1] in {"restart", "kickstart", "bootout", "bootstrap"} for cmd in h.calls)


@pytest.mark.parametrize("host", [True], indirect=True, ids=["macos"])
def test_launchd_waits_until_async_bootout_finishes(host):
    h = host
    h.print_codes = [0, 0, 113]
    assert execute(h) == "applied"
    assert h.sleeps == [0.25, 0.25]
    actions = [cmd[1] for cmd in h.calls if cmd[0] == "launchctl"]
    assert actions == ["print", "bootout", "print", "print", "print", "bootstrap", "print", "kickstart"]
    assert h.launchd_loaded


@pytest.mark.parametrize("host", [True], indirect=True, ids=["macos"])
@pytest.mark.parametrize("stage", ["forward", "rollback"])
@pytest.mark.parametrize("code", [5, 37])
def test_launchd_retries_first_bootstrap_failure(host, stage, code):
    h = host
    h.fail_install = stage == "rollback"
    h.bootstrap_codes = [code, 0]
    assert execute(h) == ("applied" if stage == "forward" else "rolled_back")
    assert h.sleeps == [0.25]
    assert len(h.bootstrap_envs) == 2
    assert h.bootstrap_envs[0] == h.bootstrap_envs[1]
    assert ("HERMES_INSTALL_ROOT" in h.bootstrap_envs[-1]) == (stage == "forward")
    assert h.launchd_loaded


@pytest.mark.parametrize("host", [True], indirect=True, ids=["macos"])
@pytest.mark.parametrize("stage", ["forward", "rollback"])
def test_launchd_exhausted_bootstrap_restores_and_loads_previous_plist(host, stage):
    h = host
    h.fail_install = stage == "rollback"
    h.bootstrap_codes = [5, 37, 5, 37, 5, 0]
    assert execute(h) == ("rolled_back" if stage == "forward" else "failed")
    assert len(h.bootstrap_envs) == 6
    assert h.bootstrap_envs[-1] == {"KEEP": "yes"}
    assert h.launchd_loaded
    assert git(h.node, "rev-parse", "HEAD") == h.node_old
    assert git(h.spec, "rev-parse", "HEAD") == h.spec_old


@pytest.mark.parametrize("host", [True], indirect=True, ids=["macos"])
@pytest.mark.parametrize("failure", ["bootout", "print", "wait_timeout", "bootstrap", "command_timeout"])
def test_launchd_failure_always_attempts_previous_plist_bootstrap(host, failure):
    h = host
    if failure == "bootout":
        h.bootout_codes = [1]
    elif failure == "print":
        h.print_codes = [1]
    elif failure == "wait_timeout":
        h.print_codes = [0] * 100
    elif failure == "bootstrap":
        h.bootstrap_codes = [1]
    else:
        h.bootstrap_codes = [subprocess.TimeoutExpired("launchctl", 5)]
    assert execute(h) == "rolled_back"
    assert h.bootstrap_envs[-1] == {"KEEP": "yes"}
    assert h.launchd_loaded
    assert sum(h.sleeps) <= 10


@pytest.mark.parametrize("host", [True], indirect=True, ids=["macos"])
def test_launchd_recovery_failure_is_bounded_and_reported(host):
    h = host
    h.fail_install = True
    h.bootstrap_codes = [5] * 8
    assert execute(h) == "failed"
    assert reason(h) == "node_release:rollback_failed"
    assert len(h.bootstrap_envs) == 8
    assert h.bootstrap_envs[-1] == {"KEEP": "yes"}
    assert not h.launchd_loaded
    assert sum(h.sleeps) == 3.5


@pytest.mark.parametrize("host", [True], indirect=True, ids=["macos"])
@pytest.mark.parametrize("stage", ["forward", "rollback"])
@pytest.mark.parametrize("failure, job_state", [("bootout", "loaded"), ("bootstrap", "unloaded"),
                                               ("probe", "unknown")])
def test_launchd_restore_write_failure_holds_without_bootstrap(host, monkeypatch, stage, failure, job_state):
    h = host
    h.fail_install = stage == "rollback"
    if failure == "bootout":
        h.bootout_codes = [1]
    else:
        h.bootstrap_codes = [1]
    if failure == "probe":
        h.print_codes = [113, subprocess.TimeoutExpired("launchctl", 1)]
    patch_mac = deps.ServiceEnvironment.patch_mac
    failed_writes = []
    def fail_recovery_write(service, values):
        # During rollback restore_files() writes the old plist first; fail only
        # the recovery write after launchd has rejected bootout/bootstrap.
        if values == service.old and any(cmd[1] == "bootout" for cmd in h.calls):
            failed_writes.append(len(h.calls))
            raise OSError("fixture restore write failed")
        patch_mac(service, values)
    monkeypatch.setattr(deps.ServiceEnvironment, "patch_mac", fail_recovery_write)

    assert execute(h) == "deferred"
    assert reason(h) == "node_release:plist_restore_failed"
    assert h.events[-1]["data"]["idle_snapshot"]["launchd_job_state"] == job_state
    assert len(failed_writes) == 1
    assert all(cmd[0:2] == ["launchctl", "print"] for cmd in h.calls[failed_writes[0]:])
    assert h.launchd_loaded == (failure == "bootout")
    assert len(h.bootstrap_envs) == (0 if failure == "bootout" else 1)
    assert not any(cmd[1] == "kickstart" for cmd in h.calls)
    assert not h.proofs
    assert h.ops.node_release.service.reload_needed
    assert h.ops.node_release.service.changed == (stage == "forward")
    env = plistlib.loads(h.plist.read_bytes())["EnvironmentVariables"]
    if stage == "forward":
        assert env["HERMES_INSTALL_ROOT"] == str(h.install)
        assert h.installs == [(h.node_new, h.spec_new)]
        assert not h.ops.node_release.rollback_attempted
    else:
        assert env == {"KEEP": "yes"}
        assert h.installs == [(h.node_new, h.spec_new), (h.node_old, h.spec_old)]
    journal = [json.loads(line) for line in (h.state.state_dir / "journal.jsonl").read_text().splitlines()]
    assert journal[-1]["before_write"] == "node_release_hold"
    assert journal[-1]["detail"] == {"target_ref": h.node_new, "reason": "node_release:plist_restore_failed"}


def test_unverified_rollback_never_claims_running(host, monkeypatch):
    h = host
    monkeypatch.setattr(h.ops, "poll_runtime_ack", lambda *a: None)
    assert execute(h) == "failed"
    assert reason(h) == "rollback_unverified"
    assert len(h.installs) == 2
    assert not any(event["type"].endswith("rolled_back") for event in h.events)


@pytest.mark.parametrize("issue", ["dirty", "fetch", "missing_pin", "outside_main", "missing_gateway", "invalid_env"])
def test_persistent_preflight_hold_never_checks_out_either_repo(host, monkeypatch, issue):
    h = host
    expected = {"dirty": "chief_spec_dirty", "fetch": "chief_spec_fetch_failed",
                "missing_pin": "chief_spec_not_commit", "outside_main": "chief_spec_not_on_origin_main",
                "missing_gateway": "gateway_plist_missing_or_ambiguous" if h.macos else "unit_unavailable:hermes-gateway.service",
                "invalid_env": "invalid_service_env:HERMES_INSTALL_ROOT"}[issue]
    if issue == "dirty":
        (h.spec / "local.py").write_text("local change\n")
    elif issue == "fetch":
        git(h.spec, "remote", "set-url", "origin", str(h.root / "absent"))
    elif issue in {"missing_pin", "outside_main"}:
        target = "f" * 40
        if issue == "outside_main":
            git(h.spec, "config", "user.name", "Fixture")
            git(h.spec, "config", "user.email", "fixture@example.invalid")
            target = commit(h.spec, "outsider", "not on main\n")
            git(h.spec, "checkout", "--detach", h.spec_old)
        git(h.node, "checkout", "--detach", h.node_new)
        h.node_new = commit(h.node, "release/requires.json", json.dumps({**h.manifest, "chief_spec": target}))
        git(h.node, "checkout", "--detach", h.node_old)
        h.plan = verify(make_plan(target_ref=h.node_new))
    elif issue == "missing_gateway":
        h.gateway_plist.unlink()
        h.gateway_props["LoadState"] = "not-found"
    elif issue == "invalid_env":
        h.current_env["HERMES_INSTALL_ROOT"] = "relative"
        unit_env.patch_plist(h.plist, {"HERMES_INSTALL_ROOT": "relative"})
    original = h.ops.run_artifact
    def no_checkout(cmd, cwd, **kwargs):
        assert cmd[1] != "checkout", "a preflight HOLD must never expose new editable source"
        assert git(h.node, "rev-parse", "HEAD") == h.node_old
        assert git(h.spec, "rev-parse", "HEAD") == h.spec_old
        assert (h.spec / "sdk/python/spec.py").read_text() == "old\n"
        return original(cmd, cwd, **kwargs)
    monkeypatch.setattr(h.ops, "run_artifact", no_checkout)
    for _ in range(2):
        assert execute(h) == "deferred"
        assert reason(h) == "node_release:" + expected
        stopped_before_install(h)
    journal = [json.loads(line) for line in (h.state.state_dir / "journal.jsonl").read_text().splitlines()]
    held = [entry["detail"] for entry in journal if entry["before_write"] == "node_release_hold"]
    assert held == [{"target_ref": h.node_new, "reason": "node_release:" + expected}] * 2


def test_existing_valid_service_env_needs_no_gateway_derivation(host):
    h = host
    values = {"HERMES_INSTALL_ROOT": str(h.install), "HERMES_UNIT_PATHS": json.dumps([str(h.gateway_unit)])}
    h.current_env.update(values)
    unit_env.patch_plist(h.plist, values)
    h.gateway_plist.unlink()
    h.gateway_props["LoadState"] = "not-found"
    assert execute(h) == "applied"
    assert not h.dropin.exists()
    assert not any(cmd[1] in {"bootout", "bootstrap"} for cmd in h.calls)


def test_partial_inventory_conflict_holds(host):
    h = host
    other = h.root / "other-install"
    other.mkdir()
    h.current_env["HERMES_INSTALL_ROOT"] = str(other)
    unit_env.patch_plist(h.plist, {"HERMES_INSTALL_ROOT": str(other)})
    assert execute(h) == "deferred"
    assert reason(h) == "node_release:service_env_conflicts_gateway:HERMES_INSTALL_ROOT"
    stopped_before_install(h)


def test_platform_ambiguity_holds_before_spec_mutation(host, monkeypatch):
    h = host
    if h.macos:
        duplicate = h.agents / "com.hermes.gateway.plist"
        duplicate.write_bytes(plistlib.dumps({"Label": "com.hermes.gateway"}))
        expected = "gateway_plist_missing_or_ambiguous"
    else:
        h.gateway_props["WorkingDirectory"] = str(h.home)
        expected = "gateway_install_root_ambiguous"
    assert execute(h) == "deferred"
    assert reason(h) == "node_release:" + expected
    stopped_before_install(h)


def test_existing_dropin_or_missing_gui_holds(host, monkeypatch):
    h = host
    if h.macos:
        monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=113))
        expected = "gui_unavailable"
    else:
        h.dropin.parent.mkdir()
        h.dropin.write_text("[Service]\n# administrator owned\n")
        expected = "managed_drop_in_conflicts"
    assert execute(h) == "deferred"
    assert reason(h) == "node_release:" + expected
    stopped_before_install(h)


@pytest.mark.parametrize("unexpected", [False, True])
def test_hold_after_spec_checkout_restores_both_repos_and_settings(host, monkeypatch, unexpected):
    h = host
    apply = deps.ServiceEnvironment.apply
    def fail_after_write(service):
        apply(service)
        if unexpected:
            raise OSError("fixture file failure")
        deps.hold("fixture_after_service_write")
    monkeypatch.setattr(deps.ServiceEnvironment, "apply", fail_after_write)
    assert execute(h) == "deferred"
    assert reason(h) == ("node_release:dependency_or_service_apply_failed" if unexpected
                         else "node_release:fixture_after_service_write")
    stopped_before_install(h)
    assert not h.dropin.exists()
    assert plistlib.loads(h.plist.read_bytes())["EnvironmentVariables"] == {"KEEP": "yes"}


def test_cleanup_failure_still_restores_both_repositories(host, monkeypatch):
    h = host
    h.fail_install = True
    def fail(service):
        raise OSError("fixture restore failure")
    monkeypatch.setattr(deps.ServiceEnvironment, "restore", fail)
    assert execute(h) == "failed"
    assert reason(h) == "node_release:rollback_failed"
    assert git(h.spec, "rev-parse", "HEAD") == h.spec_old
    assert git(h.node, "rev-parse", "HEAD") == h.node_old
    assert len(h.installs) == 1


def test_malformed_release_restores_node_before_holding(host):
    h = host
    git(h.node, "checkout", "--detach", h.node_new)
    target = commit(h.node, "release/requires.json", "{broken")
    git(h.node, "checkout", "--detach", h.node_old)
    h.plan = verify(make_plan(target_ref=target))
    assert execute(h) == "deferred"
    assert reason(h) == "node_release:manifest_unreadable_or_invalid"
    stopped_before_install(h)


def test_release_can_intentionally_pin_an_older_reachable_spec(host):
    h = host
    git(h.spec, "checkout", "--detach", h.spec_new)
    git(h.node, "checkout", "--detach", h.node_new)
    target = commit(h.node, "release/requires.json", json.dumps({**h.manifest, "chief_spec": h.spec_old}))
    git(h.node, "checkout", "--detach", h.node_old)
    h.plan = verify(make_plan(target_ref=target))
    assert execute(h) == "applied"
    assert h.installs == [(target, h.spec_old)]


@pytest.mark.parametrize("data", [[], {}, {"chief_spec": "abcdef0", "env_required": []},
    {"chief_spec": "a" * 40, "env_required": ["PATH"]},
    {"chief_spec": "a" * 40, "env_required": ["HERMES_INSTALL_ROOT", "HERMES_INSTALL_ROOT"]},
    {"chief_spec": "a" * 40, "env_required": [], "path": "/arbitrary"},
    {"chief_spec": "0" * 40, "env_required": []}])
def test_manifest_rejects_unsupported_or_malformed_contract(tmp_path, data):
    with pytest.raises(core.Deferred, match="manifest_invalid_schema"):
        deps.parse_requirements(json.dumps(data))


@pytest.mark.parametrize("kind", ["symlink", "parent_symlink", "directory", "oversize", "bad_json"])
def test_manifest_git_objects_are_bounded_and_fail_closed(host, kind):
    h = host
    git(h.node, "checkout", "--detach", h.node_new)
    path = h.node / "release/requires.json"
    path.unlink()
    if kind == "symlink":
        path.symlink_to(h.root / "missing")
    elif kind == "parent_symlink":
        path.parent.rmdir()
        path.parent.symlink_to(h.root / "missing")
    elif kind == "directory":
        path.mkdir()
        (path / "child").write_text("fixture")
    else:
        path.write_text("x" * (9000 if kind == "oversize" else 1))
    git(h.node, "add", "release")
    git(h.node, "commit", "-m", "fixture invalid manifest")
    target = git(h.node, "rev-parse", "HEAD")
    git(h.node, "checkout", "--detach", h.node_old)
    h.plan = verify(make_plan(target_ref=target))
    assert execute(h) == "deferred"
    assert reason(h).startswith("node_release:manifest_")
    assert not any(cmd[1] == "checkout" for cmd in h.calls)
    if kind != "bad_json":
        assert not any(cmd[1] == "show" for cmd in h.calls)
    stopped_before_install(h)


SYSTEMD_CAPTURES = json.loads((pathlib.Path(__file__).parent / "fixtures/systemctl-environment-255.json").read_text())


@pytest.mark.parametrize("case", SYSTEMD_CAPTURES["cases"])
def test_environment_parses_systemctl_renderer_captures(case):
    props = dict(line.split("=", 1) for line in case["output"].splitlines())
    assert deps.environment(props) == case["expected"]


def test_environment_parses_real_systemctl_capture():
    # Provided read-only capture from h-do1's Linux systemd; kept byte-for-byte.
    output = (pathlib.Path(__file__).parent / "fixtures/systemctl-environment-real.txt").read_text()
    props = dict(line.split("=", 1) for line in output.splitlines())
    env = deps.environment(props)
    assert env == {"HERMES_INSTALL_ROOT": "/usr/local/lib/hermes-agent",
                   "HERMES_UNIT_PATHS": '["/root/.config/systemd/user/hermes-gateway.service"]'}
    assert json.loads(env["HERMES_UNIT_PATHS"]) == ["/root/.config/systemd/user/hermes-gateway.service"]


@pytest.mark.parametrize("rendered, expected", [
    ('HERMES_UNIT_PATHS=["/etc/gateway.service"] OTHER=a=b',
     {"HERMES_UNIT_PATHS": '["/etc/gateway.service"]', "OTHER": "a=b"}),
    (r'"SPACE=a\x20b" "QUOTE=\x22quoted\x22"', {"SPACE": "a b", "QUOTE": '"quoted"'}),
    (r'"UTF8=caf\xc3\xa9" "OCTAL=\141\075\142"', {"UTF8": "café", "OCTAL": "a=b"}),
    (r'"UNICODE=\u00e9\U0001f600"', {"UNICODE": "é😀"}),
])
def test_environment_literal_words_and_systemd_c_escapes(rendered, expected):
    assert deps.environment({"Environment": rendered}) == expected


@pytest.mark.parametrize("value", ['"A=unterminated', '"A=one"junk', r'"A=\q"',
                                  r'"A=\x0"', r'"A=\x00"', r'"A=\Uffffffff"', "MISSING_EQUALS"])
def test_environment_invalid_rendering_holds(value):
    with pytest.raises(core.Deferred, match="unit_environment_unparseable"):
        deps.environment({"Environment": value})


@pytest.mark.parametrize("host", [False], indirect=True, ids=["linux"])
@pytest.mark.parametrize("existing", [False, True])
def test_linux_environment_with_spaces_quotes_equals_and_json(host, existing):
    h = host
    root = h.root / 'install "quoted"=café'
    (root / "hermes_cli").mkdir(parents=True)
    extra = h.root / 'unit "quoted"=name.service'
    extra.touch()
    h.gateway_props.update(WorkingDirectory=str(root), DropInPaths=systemd_quote(str(extra)))
    values = {"HERMES_INSTALL_ROOT": str(root),
              "HERMES_UNIT_PATHS": json.dumps([str(h.gateway_unit), str(extra)])}
    if existing:
        h.current_env.update(values)
    assert execute(h) == "applied"
    actual = deps.environment(deps.unit_properties("chief-node.service"))
    assert actual == values
    assert h.dropin.exists() == (not existing)


def test_linux_environment_file_and_unset_overrides_hold(tmp_path):
    envfile = tmp_path / "node.env"
    envfile.write_text("CHIEF_NODE_ID=h-fixture\n")
    props = {"EnvironmentFiles": str(envfile) + " (ignore_errors=yes)"}
    deps.check_overrides(props, sorted(deps.ENV_KEYS))
    envfile.write_text("HERMES_INSTALL_ROOT=/somewhere\n")
    with pytest.raises(core.Deferred, match="unit_environment_file_overrides:HERMES_INSTALL_ROOT"):
        deps.check_overrides(props, sorted(deps.ENV_KEYS))
    with pytest.raises(core.Deferred, match="unit_unsets_required_env:HERMES_UNIT_PATHS"):
        deps.check_overrides({"UnsetEnvironment": "HERMES_UNIT_PATHS"}, sorted(deps.ENV_KEYS))


def test_plist_patch_preserves_unrelated_settings(tmp_path):
    path = tmp_path / "node.plist"
    original = {"Label": "com.chief.node", "ProgramArguments": ["python", "node"],
                "EnvironmentVariables": {"KEEP": "value"}, "KeepAlive": True}
    path.write_bytes(plistlib.dumps(original))
    path.chmod(0o640)
    unit_env.patch_plist(path, {"HERMES_INSTALL_ROOT": "/test"})
    assert plistlib.loads(path.read_bytes())["EnvironmentVariables"]["KEEP"] == "value"
    unit_env.patch_plist(path, {"HERMES_INSTALL_ROOT": None})
    assert plistlib.loads(path.read_bytes()) == original
    assert path.stat().st_mode & 0o777 == 0o640


def test_macos_git_install_and_plist_writer_drop_to_runtime_user(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "IS_MACOS", True)
    monkeypatch.setenv("CHIEF_RUNTIME_USER", "fixture")
    monkeypatch.setenv("CHIEF_CODE_ROOT", str(tmp_path))
    monkeypatch.delenv("CHIEF_NODE_ID", raising=False)
    account = SimpleNamespace(pw_uid=502, pw_gid=20, pw_dir=str(tmp_path))
    monkeypatch.setattr(core.pwd, "getpwnam", lambda name: account)
    calls = []
    monkeypatch.setattr(core.subprocess, "run", lambda cmd, **kwargs: calls.append((cmd, kwargs))
                        or SimpleNamespace(returncode=3 if cmd[1] == "print" else 0))
    monkeypatch.setattr(core.shutil, "which", lambda *a, **k: "/fixture/uv")
    ops = core.HostOps(core.LocalState(tmp_path), SimpleNamespace())
    ops.run_artifact(["/usr/bin/git", "fetch", "origin"], str(tmp_path / "chief-spec"))
    ops.install_restart_required(verify(make_plan()))
    service = deps.ServiceEnvironment(ops, [])
    service.path = tmp_path / "node.plist"
    service.patch_mac({"HERMES_INSTALL_ROOT": "/test"})
    monkeypatch.setattr(core, "_resolve_tool", lambda name: name)
    monkeypatch.setattr(core, "_launchd_target", lambda *args: "gui/502/com.chief.node")
    service.reload_needed = True
    service.reload_launchd()
    for _, kwargs in calls:
        assert (kwargs["user"], kwargs["group"], kwargs["extra_groups"]) == (502, 20, [])
        assert kwargs["env"]["HOME"] == str(tmp_path)
    assert calls[1][0][-5:] == ["-q", "-e", "../chief-spec/sdk/python", "-e", "."]
