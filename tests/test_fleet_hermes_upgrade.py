"""Offline host upgrades: temporary checkouts, fake installer/herdr/service managers.

The process-group shim refuses every PID outside this fixture. No live services,
network, host config or host Hermes executable are used.
"""
import ast
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import sqlite3
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/fleet-hermes-upgrade"
REAL_GIT = shutil.which("git")
REAL_RSYNC = shutil.which("rsync")
SID = "20261128_120000_abcdef"
LOCAL_SID = "local-" + "a" * 64


def executable(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(0o755)


def fingerprint(root):
    return {str(p.relative_to(root)): (p.lstat().st_mode, p.lstat().st_mtime_ns,
            os.readlink(p) if p.is_symlink() else hashlib.sha256(p.read_bytes()).hexdigest()
            if p.is_file() else None) for p in root.rglob("*")}


class Host:
    def __init__(self, tmp):
        self.tmp = tmp
        self.home = tmp / "home with spaces"
        self.hh = self.home / ".hermes"
        self.install = self.hh / "hermes-agent"
        self.install.mkdir(parents=True)
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.env = {}
        self.env.update(HOME=str(self.home), PATH=str(self.bin) + ":" + os.environ["PATH"],
                        TEST_ROOT=str(tmp), REAL_GIT=REAL_GIT, REAL_RSYNC=REAL_RSYNC,
                        GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                        GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
                        HERDR_PANE_ID="w1:p3", HERDR_SESSION="ws",
                        PYTHONDONTWRITEBYTECODE="1",
                        FLEET_HERMES_IDLE_TIMEOUT="3", FLEET_HERMES_READY_TIMEOUT="0.3",
                        FLEET_HERMES_POLL_INTERVAL="0.01")
        (tmp / "calls").write_text("")
        (self.install / "tracked").write_text("old")
        (self.install / ".gitignore").write_text(".hermes/\n")
        self.git("init", "--initial-branch=main")
        self.git("add", ".")
        self.git("commit", "-m", "old")
        self.old = self.git("rev-parse", "HEAD")
        self.git("tag", "v0.21.5")
        (self.install / "tracked").write_text("new")
        self.git("commit", "-am", "new")
        self.new = self.git("rev-parse", "HEAD")
        (tmp / "upstream-sha").write_text(self.new)
        self.git("tag", "v0.23.5")
        self.git("remote", "add", "origin", "https://github.com/NousResearch/hermes-agent.git")
        self.git("update-ref", "refs/remotes/origin/main", self.new)
        self.git("checkout", "--detach", self.old)
        self.launcher = self.home / ".local/bin/hermes"
        self.runtime = self.install / ".hermes/bin/hermes"
        # Real official launcher format; body is parsed, never shell-evaluated.
        import shlex
        body = "import runpy, sys\nsys.path.insert(0, %r)\nrunpy.run_path(%r, run_name='__main__')\n" % (str(self.install), str(tmp / "driver.py"))
        self.official = "#!/bin/sh\nexec %s -I -c %s \"$@\"\n" % (sys.executable, shlex.quote(body))
        executable(self.runtime, self.official)
        self.launcher.parent.mkdir(parents=True)
        self.launcher.symlink_to(self.runtime)
        (self.hh / "config.yaml").write_text("original config\n")
        (self.home / ".zshrc").write_text("original rc\n")
        self.plugin = self.hh / "plugins/herdr-agent-state/__init__.py"
        self.plugin.parent.mkdir(parents=True)
        self.plugin.write_text("# original plugin\n")
        with sqlite3.connect(str(self.hh / "state.db")) as c:
            c.execute("create table sessions(id text, end_reason text, parent_session_id text, started_at real)")
            for sid in [SID, LOCAL_SID, "20261128_130000_abcdef"]:
                c.execute("insert into sessions values (?, null, null, 1)", (sid,))
        (self.hh / "hmw").mkdir()
        self.ledger = self.hh / "hmw/ws.ledger.json"
        self.ledger.write_text(json.dumps({"entries": [
            {"live_tab_id": "w1:t%d" % i, "tab_label": "tab%d" % i,
             "state": "lost" if i == 2 else "live", "panes": [
                 {"pane_id": "w1:p%d" % i, "session_id": sid, "sid_source": "lease",
                  "pane_label": "tab%d" % i}]}
            for i, sid in enumerate([SID, LOCAL_SID, "20261128_130000_abcdef"], 1)]}))
        (tmp / "state.json").write_text(json.dumps({"panes": [
            {"pane_id": "w1:p%d" % i, "tab_id": "w1:t%d" % i, "label": "tab%d" % i,
             "agent": None if i == 2 else "hermes", "agent_status": "idle",
             "agent_session": {"value": "stale-parent"}, "shell": i == 2, "runs": 0}
            for i in range(1, 4)]}))
        prefix = 'FIXTURE_ROOT = %r\n' % str(tmp)
        (tmp / "driver.py").write_text(prefix + DRIVER)
        (tmp / "harness.py").write_text(prefix + SITE + HARNESS)
        executable(self.bin / 'python3', '#!%s\n' % sys.executable + prefix + SITE + HARNESS)
        (tmp / "plugin.py").write_text(PLUGIN)
        for cmd in ["herdr", "curl", "systemctl", "systemd-run", "launchctl", "uname", "rsync", "git"]:
            executable(self.bin / cmd, "#!%s\n" % sys.executable + prefix + DRIVER)
        self.controls()

    def controls(self):
        (self.tmp / 'controls.json').write_text(json.dumps(
            dict({k: v for k, v in self.env.items() if k.startswith(('TEST_', 'REAL_'))},
                 INSTALL_DIR=str(self.install))))

    def git(self, *args):
        return subprocess.check_output([REAL_GIT, "-C", str(self.install), *args], env=self.env,
                                       stderr=subprocess.DEVNULL, text=True).strip()

    def run(self, *args):
        self.controls()
        return subprocess.run(["bash", str(SCRIPT), "v0.23.5", *args], env=self.env,
                              text=True, capture_output=True, timeout=20)

    def calls(self, name=None):
        rows = [json.loads(line) for line in (self.tmp / "calls").read_text().splitlines()]
        return [r for r in rows if name is None or r[0] == name]

    def state(self, **changes):
        path = self.tmp / "state.json"
        data = json.loads(path.read_text())
        data.update(changes)
        path.write_text(json.dumps(data))

    def runs(self):
        return [c[5] for c in self.calls("herdr") if c[3:5] == ["pane", "run"]]

    def report(self):
        files = list((self.home / '.local/state/fleet-hermes-upgrade').glob('*/status.json'))
        assert len(files) == 1
        return json.loads(files[0].read_text())

    def logs(self):
        state = self.home / '.local/state/fleet-hermes-upgrade'
        return ''.join(p.read_text() for p in state.glob('*/*')
                       if p.name in ('status.json', 'run.log'))


SITE = '''import json, os, pathlib, signal, sys, time
root = pathlib.Path(FIXTURE_ROOT)
if '--worker' in sys.argv:
    (root / 'worker-env.json').write_text(json.dumps(dict(os.environ)))
def killpg(pg, sig):
    assert 900001 <= pg <= 900003 and sig == signal.SIGTERM, (pg, sig)
    with (root / 'calls').open('a') as f: f.write(json.dumps(['killpg', pg, int(sig)]) + '\\n')
    p = root / 'state.json'
    s = json.loads(p.read_text())
    s['panes'][pg - 900001]['shell'] = True
    p.write_text(json.dumps(s))
os.killpg = killpg
'''

HARNESS = '''
import runpy
args = sys.argv[1:]
if args[0] == '-B': args = args[1:]
if args[0] == '-c':
    sys.argv = ['-c'] + args[2:]
    exec(compile(args[1], '<entry point>', 'exec'))
else:
    sys.argv = args
    runpy.run_path(args[0], run_name='__main__')
'''

PLUGIN = '''import os, subprocess
def _pane_id() -> str | None:
    if os.environ.get("HERDR_ENV") != "1":
        return None
    return os.environ.get("HERDR_PANE_ID", "").strip() or None
def _send_session():
    command = [os.environ.get("HERDR_BIN_PATH") or "herdr"]
    try:
        kwargs = {"timeout": 1, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        subprocess.run(command, **kwargs)
    except Exception:
        pass
def _session_observed(**kwargs) -> None:
    if kwargs.get("platform") == "cli":
        _report_session("resume", **kwargs)
'''

DRIVER = r'''import json, os, pathlib, plistlib, shutil, subprocess, sys
root = pathlib.Path(FIXTURE_ROOT)
controls = json.loads((root / 'controls.json').read_text())
home = pathlib.Path(os.environ['HOME'])
hh = pathlib.Path(os.environ.get('HERMES_HOME', str(home / '.hermes')))
install = pathlib.Path(controls['INSTALL_DIR'])
cmd = pathlib.Path(sys.argv[0]).name
if cmd == 'driver.py': cmd = 'hermes'
a = sys.argv[1:]
def run_job(command):
    command = list(command)
    assert command[:2] == ['/usr/bin/env', '-i']
    index = 2
    while '=' in command[index]: index += 1
    worker = command[index:]
    command[index:] = [worker[0], '-B', str(root / 'harness.py'), *worker[2:]]
    return subprocess.run(command, env={}).returncode

with (root / 'calls').open('a') as f: f.write(json.dumps([cmd] + a) + '\n')
if cmd == 'git':
    assert '-C' in a and pathlib.Path(a[a.index('-C') + 1]).resolve().is_relative_to(root)
    if 'ls-remote' in a:
        if controls.get('TEST_LSREMOTE_FAIL') and (root / 'worker-started').exists(): sys.exit(1)
        ref = 'refs/tags/v0.23.5'
        sha = (root / 'upstream-sha').read_text()
        print(sha + '\t' + ref)
    else:
        os.execv(controls['REAL_GIT'], [controls['REAL_GIT']] + a)
elif cmd == 'uname': print(controls.get('TEST_OS', 'Linux'))
elif cmd == 'rsync':
    assert all(str(root) in p for p in a[-2:])
    if controls.get('TEST_BACKUP_FAIL'): sys.exit(1)
    if '--delete' in a and controls.get('TEST_ROLLBACK_RSYNC'):
        sys.exit(1 if controls['TEST_ROLLBACK_RSYNC'] == 'fail' else 0)
    # macOS rsync may exec a local receiver via PATH. Its --server invocation
    # must reach the real rsync, not this client-only, fixture-confined shim.
    rsync = controls['REAL_RSYNC']
    rsync_env = dict(os.environ, PATH=str(pathlib.Path(rsync).parent) + os.pathsep + os.defpath)
    if controls.get('TEST_BACKUP_RACE') and a[-1].endswith('/install/'):
        result = subprocess.run([rsync] + a, env=rsync_env)
        (pathlib.Path(a[-2]) / 'tracked').write_text('concurrent local build')
        sys.exit(result.returncode)
    os.execve(rsync, [rsync] + a, rsync_env)
elif cmd == 'curl':
    assert a[-1] == ('https://raw.githubusercontent.com/NousResearch/hermes-agent/'
                    + (root / 'upstream-sha').read_text() + '/scripts/install.sh')
    dest = pathlib.Path(a[a.index('-o') + 1])
    dest.write_text('#!/bin/bash\nexec ' + sys.executable + ' "' + str(root / 'installer.py') + '" "$@"\n')
    (root / 'installer.py').write_text('FIXTURE_ROOT = %r\n' % str(root) + INSTALLER)
elif cmd == 'systemd-run':
    assert '--user' in a and '--property=KillMode=process' in a
    if controls.get('TEST_SCHEDULER_FAIL'): sys.exit(1)
    (root / 'worker-started').touch()
    if controls.get('TEST_POLICY_RACE'):
        marker = home / '.config/fleet-update/preserve-hermes-config'
        marker.parent.mkdir(parents=True)
        marker.touch()
    sys.exit(run_job(a[a.index('--')+1:]))
elif cmd == 'launchctl':
    if a[0] == 'bootstrap':
        (root / 'worker-started').touch()
        p = plistlib.loads(pathlib.Path(a[2]).read_bytes())
        assert p['AbandonProcessGroup'] is True and p['RunAtLoad'] is True
        (root / 'job.plist').write_bytes(plistlib.dumps(p))
        sys.exit(run_job(p['ProgramArguments']))
elif cmd == 'systemctl':
    if 'show' in a: print('not-found' if controls.get('TEST_SYSTEM_DASHBOARD') else 'loaded')
    if 'is-active' in a: print('active')
    if controls.get('TEST_RESTART_FAIL') and 'restart' in a: sys.exit(1)
elif cmd == 'hermes':
    if a == ['--version']:
        print('Hermes Agent v0.23.5')
    elif a[:2] == ['config', 'set']:
        with (hh / 'config.yaml').open('a') as f: f.write(' '.join(a[2:]) + '\n')
    elif a[:2] == ['gateway', 'status']:
        new = subprocess.check_output([controls['REAL_GIT'], '-C', str(install), 'rev-parse', 'HEAD'], text=True).strip() == (root / 'upstream-sha').read_text()
        print('runtime-protocol incompatibility' if controls.get('TEST_PROTOCOL_FAIL') and new else 'running')
    elif a[:2] == ['chat', '-q']:
        prompt = a[2]
        token = ''.join(prompt.split('`')[1::2]) if '`' in prompt else prompt.split()[-1]
        if controls.get('TEST_SMOKE_ECHO'):
            # A wrapped prompt and a session title can both omit the instruction.
            print(prompt.replace('Reply with exactly: ', 'Reply with exactly:\n'))
            print('Session title: ' + prompt.split()[-1])
        else:
            print(prompt)
            if not controls.get('TEST_SMOKE_FAIL'): print(token)
        print('\n'.join('summary' for _ in range(20)))
        print('FAKE_SECRET_MUST_NOT_LEAK')
        if controls.get('TEST_SMOKE_EXIT'): sys.exit(1)
elif cmd == 'herdr':
    p = root / 'state.json'
    s = json.loads(p.read_text())
    if a[:2] == ['--session', 'ws']: a = a[2:]
    if a[:2] == ['integration', 'install']:
        plugin = hh / 'plugins/herdr-agent-state/__init__.py'
        plugin.write_text('unknown plugin' if controls.get('TEST_PLUGIN_DRIFT') else (root / 'plugin.py').read_text())
        if controls.get('TEST_PLUGIN_SIBLINGS'):
            (plugin.parent / 'helper.py').write_text('changed helper')
            (plugin.parent / 'new.py').write_text('new helper')
            (plugin.parent / 'old.py').unlink()
    elif a[:2] == ['pane', 'list']:
        if controls.get('TEST_NEW_PANE') and s['panes'][0]['runs']:
            s['panes'].append({'pane_id': 'w1:p4', 'tab_id': 'w1:t4', 'agent': 'hermes'})
        print(json.dumps({'result': {'panes': s['panes']}}))
    elif a[:2] == ['pane', 'report-agent-session']: pass
    else:
        pane = next(v for v in s['panes'] if v['pane_id'] == a[3 if a[1] == 'process-info' else 2])
        i = int(pane['pane_id'][-1])
        if a[1] == 'get':
            if controls.get('TEST_CLOSED_PANE') and i == 2 and s['panes'][0]['runs']: sys.exit(1)
            if pane.get('busy_reads', 0):
                pane['busy_reads'] -= 1
                pane['agent_status'] = 'working'
            elif not pane.get('always_busy'): pane['agent_status'] = 'idle'
            if s.get('become_busy') and i == 1 and pane.get('reads', 0) > 0:
                pane['agent_status'] = 'working'
            pane['reads'] = pane.get('reads', 0) + 1
            if controls.get('TEST_BUSY_RACE') and i == 2 and pane['reads'] == 2:
                pane['agent_status'] = 'working'
            print(json.dumps({'result': {'pane': pane}}))
        elif a[1] == 'process-info':
            if controls.get('TEST_PROCINFO_NULL') and i == 1 and (install / 'tracked').read_text() == 'new':
                print(json.dumps({'result': {'process_info': None}}))
                sys.exit(0)
            shell = pane['shell']
            print(json.dumps({'result': {'process_info': {
                'foreground_process_group_id': 800000+i if shell or s.get('unsafe_pg') else 900000+i,
                'shell_pid': 800000+i, 'foreground_processes': [
                    {'name': 'zsh' if shell else 'hermes', 'pid': 800000+i if shell else 900000+i}]}}}))
        elif a[1] == 'run':
            assert '/exit' not in a[3]
            pane['runs'] += 1
            pane['shell'] = False
            import shlex
            if not controls.get('TEST_STALE_READY'):
                pane['agent_session'] = {'value': shlex.split(a[3])[-1]}
        elif a[1] == 'read':
            assert '--source' in a and 'visible' in a
            if not (controls.get('TEST_CANARY_FAIL') and i == 1 and pane['runs'] == 1): print('ready  │')
        else: raise AssertionError(a)
        p.write_text(json.dumps(s))
else: raise AssertionError(cmd)
'''
# Keep installer writes inside the fixture, including a deliberate partial failure.
DRIVER = "INSTALLER = " + repr(r'''import json, os, pathlib, subprocess, sys
root = pathlib.Path(FIXTURE_ROOT)
controls = json.loads((root / 'controls.json').read_text())
home = pathlib.Path(os.environ['HOME'])
a = sys.argv[1:]
with (root / 'calls').open('a') as f: f.write(json.dumps(['installer'] + a) + '\n')
install = pathlib.Path(a[a.index('--dir') + 1])
assert '--channel' in a and a[a.index('--channel')+1] == 'stable'
assert '--commit' in a
assert (root in install.parents)
subprocess.check_call([controls['REAL_GIT'], '-C', str(install), 'checkout', '--detach', a[a.index('--commit')+1]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
if controls.get('TEST_ROLLBACK_COLLISION'):
    snapshot = next((home / 'hermes-backups').glob('fleet-hermes-*')) / 'install'
    (install / '.hermes/payload').write_text('new payload')
    (install / '.hermes/installer-added').write_text('remove on rollback')
    collisions = []
    for name in ('.git/HEAD', 'tracked', '.hermes/payload'):
        saved, changed = snapshot / name, install / name
        assert saved.read_bytes() != changed.read_bytes()
        assert saved.stat().st_size == changed.stat().st_size
        os.utime(changed, ns=(saved.stat().st_atime_ns, saved.stat().st_mtime_ns))
        assert saved.stat().st_mtime_ns == changed.stat().st_mtime_ns
        collisions.append(name)
    (root / 'collisions.json').write_text(json.dumps(collisions))
(home / '.zshrc').write_text('installer rc\n')
(home / '.zprofile').write_text('installer new rc\n')
print('FAKE_SECRET_MUST_NOT_LEAK')
if controls.get('TEST_INSTALL_FAIL'): sys.exit(1)
''') + "\n" + DRIVER


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def test_dry_run_is_read_only_and_complete(host):
    before = fingerprint(host.home)
    r = host.run("--dry-run")
    assert r.returncode == 0, r.stderr
    for word in ["v0.23.5", "stable", "backup", "smoke", "canary", "w1:p3", str(host.install)]:
        assert word in r.stdout
    assert fingerprint(host.home) == before
    assert not any(c[0] in {"curl", "installer", "rsync", "systemd-run", "systemctl", "launchctl", "hermes", "killpg"} for c in host.calls())


@pytest.mark.parametrize("marker", ["preserve-hermes-config", "modules-attended"])
@pytest.mark.parametrize("dry", [False, True])
def test_policy_refusal_writes_nothing(host, marker, dry):
    path = host.home / ".config/fleet-update" / marker
    path.parent.mkdir(parents=True)
    path.touch()
    before = fingerprint(host.home)
    r = host.run(*(["--dry-run"] if dry else []))
    assert r.returncode != 0 and marker in r.stderr
    assert fingerprint(host.home) == before
    assert not host.calls()


@pytest.mark.parametrize("kind", ["dirty", "staged", "untracked", "commit", "fork"])
def test_local_build_refused_before_writes(host, kind):
    if kind in ("dirty", "staged", "commit"):
        (host.install / "tracked").write_text("local change")
        if kind != "dirty": host.git("add", ".")
        if kind == "commit":
            host.git("commit", "-m", "local")
            host.git("tag", "v9.9.9")  # A local tag must not launder a local commit.
    elif kind == "untracked": (host.install / "private.patch").write_text("local")
    else: host.git("remote", "set-url", "origin", "https://example.invalid/fork.git")
    before = fingerprint(host.home)
    r = host.run()
    assert r.returncode != 0 and "LOCAL BUILD" in r.stderr
    assert fingerprint(host.home) == before
    assert not any(c[0] in {"curl", "installer", "rsync", "systemd-run", "launchctl", "hermes"} for c in host.calls())


def test_attended_overrides_only_attended_marker(host):
    path = host.home / ".config/fleet-update"
    path.mkdir(parents=True)
    (path / "modules-attended").touch()
    assert host.run("--attended", "--dry-run").returncode == 0
    (path / "preserve-hermes-config").touch()
    r = host.run("--attended", "--dry-run")
    assert r.returncode != 0 and "preserve-hermes-config" in r.stderr


@pytest.mark.parametrize("osname", ["Linux", "Darwin"])
def test_upgrade_detached_backups_compat_smoke_all_tabs(host, osname):
    host.env['TEST_OS'] = osname
    r = host.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.git("rev-parse", "HEAD") == host.new
    assert host.runs() == ["w1:p1", "w1:p2", "w1:p3"]
    calls = host.calls()
    assert sum(c[0] == 'killpg' for c in calls) == 2  # memguard-lost shell needs no signal
    run_cmds = [c[-1] for c in calls if c[3:5] == ['pane', 'run']]
    assert all('stale-parent' not in c for c in run_cmds)
    assert any(LOCAL_SID in c for c in run_cmds)
    assert 'FLEET-HERDR-LAUNCHER' in host.launcher.read_text()
    plugin = host.plugin.read_text()
    assert 'session_env' in plugin and '"env": env' in plugin
    assert 'return  # FLEET-V023-PATCH' in plugin
    assert 'telemetry.shared_metrics.enabled false' in (host.hh / 'config.yaml').read_text()
    assert 'FAKE_SECRET_MUST_NOT_LEAK' not in r.stdout + r.stderr + host.logs()
    backups = list((host.home / 'hermes-backups').glob('fleet-hermes-*'))
    assert len(backups) == 1
    with sqlite3.connect(str(backups[0] / 'state.db')) as c:
        assert c.execute('select count(*) from sessions').fetchone()[0] == 3
    assert (backups[0] / 'install/tracked').read_text() == 'old'
    assert (backups[0] / 'home/config.yaml').read_text() == 'original config\n'
    assert backups[0].stat().st_mode & 0o077 == 0
    install_index = next(i for i, c in enumerate(calls) if c[0] == 'installer')
    assert len([c for c in calls[:install_index] if c[0] == 'rsync']) >= 2
    if osname == 'Linux':
        assert ['systemctl', '--user', 'restart', 'hermes-gateway.service'] in calls
        assert ['systemctl', '--user', 'restart', 'hermes-dashboard-server.service'] in calls
    else:
        job = plistlib.loads((host.tmp / 'job.plist').read_bytes())
        assert job['AbandonProcessGroup']
        assert ['hermes', 'gateway', 'start'] in calls
        assert any(c[:3] == ['launchctl', 'kickstart', '-k'] and c[-1].endswith('/com.hermes.dashboard-server') for c in calls)


@pytest.mark.parametrize("failure", ["SMOKE_FAIL", "SMOKE_EXIT", "CANARY_FAIL", "INSTALL_FAIL", "PLUGIN_DRIFT", "PROTOCOL_FAIL"])
def test_failure_rolls_back_without_moving_other_tabs(host, failure):
    host.env['TEST_' + failure] = '1'
    r = host.run()
    assert r.returncode != 0
    assert host.report()['state'] == 'failed'
    assert host.report()['detail'].endswith('; rolled back')
    assert host.git('rev-parse', 'HEAD') == host.old
    assert host.launcher.is_symlink()
    assert host.plugin.read_text() == '# original plugin\n'
    assert (host.hh / 'config.yaml').read_text() == 'original config\n'
    assert (host.home / '.zshrc').read_text() == 'original rc\n'
    assert not (host.home / '.zprofile').exists()
    assert all(p == 'w1:p1' for p in host.runs())
    assert len(host.runs()) == (2 if failure == 'CANARY_FAIL' else 0)
    assert 'FAKE_SECRET_MUST_NOT_LEAK' not in r.stdout + r.stderr + host.logs()


def test_tabs_only_no_install_backup_or_service_restart(host):
    host.git('checkout', '--detach', 'v0.23.5')
    r = host.run('--tabs-only')
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.runs() == ['w1:p1', 'w1:p2', 'w1:p3']
    assert not any(c[0] in {'installer', 'curl', 'rsync', 'systemctl'} for c in host.calls())
    assert not any(c[:3] == ['hermes', 'config', 'set'] for c in host.calls())


def test_tabs_only_wrong_version_refuses_without_writes(host):
    before = fingerprint(host.home)
    r = host.run('--tabs-only')
    assert r.returncode != 0 and 'target' in r.stderr.lower()
    assert fingerprint(host.home) == before


def test_busy_tabs_wait_and_invoking_tab_is_last(host):
    data = json.loads((host.tmp / 'state.json').read_text())
    data['panes'][1].update(busy_reads=3, agent_status='working', shell=False)
    data['panes'][2].update(busy_reads=2, agent_status='working')
    host.state(**data)
    r = host.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.runs() == ['w1:p1', 'w1:p2', 'w1:p3']
    calls = host.calls()
    for pane in ['w1:p2', 'w1:p3']:
        moves = [i for i, c in enumerate(calls) if c[3:6] == ['pane', 'run', pane]]
        assert sum(c[3:6] == ['pane', 'get', pane] for c in calls[:moves[0]]) >= 3


def test_still_busy_invoking_tab_is_never_forced(host):
    data = json.loads((host.tmp / 'state.json').read_text())
    data['panes'][2].update(always_busy=True, agent_status='working')
    host.state(**data)
    r = host.run()
    assert r.returncode != 0
    assert host.runs() == ['w1:p1', 'w1:p2']
    assert not any(c[:2] == ['killpg', 900003] for c in host.calls())


def test_unsafe_process_group_not_signalled(host):
    host.state(unsafe_pg=True)
    r = host.run()
    assert r.returncode != 0
    assert not host.calls('killpg')
    assert not host.runs()


def test_backup_failure_never_installs(host):
    host.env['TEST_BACKUP_FAIL'] = '1'
    r = host.run()
    assert r.returncode != 0
    assert not host.calls('installer') and not host.calls('systemctl')
    assert host.report()['state'] == 'failed'


def test_unverified_ledger_is_not_replaced_with_agent_session(host):
    data = json.loads(host.ledger.read_text())
    data['entries'][0]['panes'][0]['sid_source'] = 'herdr-unverified'
    host.ledger.write_text(json.dumps(data))
    before = fingerprint(host.home)
    r = host.run()
    assert r.returncode != 0 and 'ledger' in r.stderr.lower()
    assert fingerprint(host.home) == before


def test_host_python_is_39_syntax():
    ast.parse((ROOT / 'scripts/fleet_hermes_upgrade.py').read_text(), feature_version=(3, 9))


def test_stale_ready_line_is_not_a_successful_canary(host):
    host.env['TEST_STALE_READY'] = '1'
    r = host.run()
    assert r.returncode != 0
    assert host.git('rev-parse', 'HEAD') == host.old
    assert set(host.runs()) == {'w1:p1'}


def test_idle_to_working_race_does_not_signal(host):
    host.state(become_busy=True)
    r = host.run()
    assert r.returncode != 0
    assert not any(c[:2] == ['killpg', 900001] for c in host.calls())
    assert host.runs() == ['w1:p2', 'w1:p3']
    assert host.git('rev-parse', 'HEAD') == host.new
    assert host.report()['state'] == 'failed'
    assert 'w1:p1' in host.report()['detail']


def test_compaction_leaf_resumed_instead_of_old_ledger_parent(host):
    child = '20261128_150000_123abc'
    with sqlite3.connect(str(host.hh / 'state.db')) as c:
        c.execute("update sessions set end_reason='compression' where id=?", (SID,))
        c.execute('insert into sessions values (?, null, ?, 2)', (child, SID))
    r = host.run()
    assert r.returncode == 0, r.stderr
    first = next(c[-1] for c in host.calls('herdr') if c[3:6] == ['pane', 'run', 'w1:p1'])
    assert child in first and SID not in first


def test_compat_launcher_reports_resume_from_invoking_environment(host):
    assert host.run().returncode == 0
    env = dict(host.env, HERDR_ENV='1', HERDR_PANE_ID='w1:p2')
    for args in [['--resume', SID], ['-r', LOCAL_SID], ['--resume=' + SID]]:
        r = subprocess.run([str(host.launcher), *args], env=env, capture_output=True)
        assert r.returncode == 0
    reports = [c for c in host.calls('herdr') if c[1:3] == ['pane', 'report-agent-session']]
    assert len(reports) == 3
    assert all(c[3] == 'w1:p2' for c in reports)


def test_symlinked_entry_point_finds_python_helper(host):
    link = host.bin / 'fleet-hermes-upgrade'
    link.symlink_to(SCRIPT)
    r = subprocess.run(['bash', str(link), 'v0.23.5', '--dry-run'], env=host.env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_system_dashboard_fallback(host):
    host.env['TEST_SYSTEM_DASHBOARD'] = '1'
    assert host.run().returncode == 0
    assert ['systemctl', 'restart', 'hermes-dashboard-server.service'] in host.calls()


def test_scheduler_failure_does_not_install(host):
    host.env['TEST_SCHEDULER_FAIL'] = '1'
    assert host.run().returncode != 0
    assert not host.calls('installer') and not host.calls('rsync') and not host.runs()
    assert host.report()['state'] == 'failed'


def test_worker_rechecks_policy_after_submission(host):
    host.env['TEST_POLICY_RACE'] = '1'
    assert host.run().returncode != 0
    assert not host.calls('installer') and not host.calls('rsync') and not host.runs()
    assert 'preserve-hermes-config' in host.report()['detail']


@pytest.mark.parametrize('flag', ['--assume-unchanged', '--skip-worktree'])
def test_hidden_local_changes_are_refused(host, flag):
    host.git('update-index', flag, 'tracked')
    (host.install / 'tracked').write_text('hidden local build')
    before = fingerprint(host.home)
    r = host.run('--dry-run')
    assert r.returncode != 0 and 'LOCAL BUILD' in r.stderr
    assert fingerprint(host.home) == before


def test_memguard_shell_with_stale_working_status_is_resumed(host):
    data = json.loads((host.tmp / 'state.json').read_text())
    data['panes'][1].update(always_busy=True, agent_status='working', shell=True)
    host.state(**data)
    r = host.run()
    assert r.returncode == 0, r.stderr
    assert host.runs() == ['w1:p1', 'w1:p2', 'w1:p3']


def test_online_backup_includes_committed_wal_and_excludes_caches(host):
    with sqlite3.connect(str(host.hh / 'state.db')) as c:
        c.execute('pragma journal_mode=wal')
        c.execute('insert into sessions values (?, null, null, 1)', ('wal-only-session',))
        c.commit()
        for name in ['cache', 'tools', 'installs', 'image_cache', 'audio_cache']:
            (host.hh / name).mkdir()
            (host.hh / name / 'excluded').write_text('not in home snapshot')
        r = host.run()
        assert r.returncode == 0, r.stderr
        backup = next((host.home / 'hermes-backups').glob('fleet-hermes-*'))
        with sqlite3.connect(str(backup / 'state.db')) as b:
            assert b.execute('select count(*) from sessions').fetchone()[0] == 4
        for name in ['cache', 'tools', 'installs', 'image_cache', 'audio_cache', 'state.db', 'state.db-wal', 'hermes-agent']:
            assert not (backup / 'home' / name).exists()


def test_duplicate_session_mapping_refused(host):
    data = json.loads(host.ledger.read_text())
    data['entries'][1]['panes'][0]['session_id'] = SID
    host.ledger.write_text(json.dumps(data))
    before = fingerprint(host.home)
    assert host.run().returncode != 0
    assert fingerprint(host.home) == before


def test_worker_lock_prevents_second_upgrade(host):
    import fcntl
    state = host.home / '.local/state/fleet-hermes-upgrade'
    state.mkdir(parents=True)
    with (state / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert host.run().returncode != 0
    assert 'another upgrade' in host.report()['detail']
    assert not host.calls('installer') and not host.calls('rsync')


def test_generated_python_launcher_is_discovered_on_next_run(host):
    assert host.run().returncode == 0
    r = host.run('--tabs-only', '--dry-run')
    assert r.returncode == 0, r.stderr


def test_release_tag_outside_cached_main_is_verified_read_only(host):
    host.git('checkout', '--detach', 'v0.23.5')
    host.git('update-ref', 'refs/remotes/origin/main', host.old)
    before = fingerprint(host.home)
    r = host.run('--dry-run')
    assert r.returncode == 0, r.stderr
    assert fingerprint(host.home) == before


def test_custom_home_and_external_install_are_retained(host):
    old_install = host.install
    custom = host.home / 'custom Hermes home'
    host.hh.rename(custom)
    external = host.tmp / 'system/lib/hermes-agent'
    external.parent.mkdir(parents=True)
    (custom / 'hermes-agent').rename(external)
    host.hh, host.install = custom, external
    host.env['HERMES_HOME'] = str(custom)
    host.runtime = external / '.hermes/bin/hermes'
    host.runtime.write_text(host.official.replace(str(old_install), str(external)))
    host.launcher.unlink()
    host.launcher.symlink_to(host.runtime)
    r = host.run()
    assert r.returncode == 0, r.stderr
    call = host.calls('installer')[0]
    assert call[call.index('--dir') + 1] == str(external)
    assert call[call.index('--hermes-home') + 1] == str(custom)
    assert not (host.home / '.hermes').exists()


def test_rollback_restores_symlinked_config_target(host):
    config = host.hh / 'config.yaml'
    target = host.tmp / 'synced-config.yaml'
    config.rename(target)
    config.symlink_to(target)
    host.env['TEST_SMOKE_FAIL'] = '1'
    assert host.run().returncode != 0
    assert config.is_symlink()
    assert target.read_text() == 'original config\n'


def test_local_edit_during_backup_prevents_installer_and_is_retained(host):
    host.env['TEST_BACKUP_RACE'] = '1'
    assert host.run().returncode != 0
    assert not host.calls('installer')
    assert (host.install / 'tracked').read_text() == 'concurrent local build'


def test_r2_null_process_info_rolls_back(host):
    host.env['TEST_PROCINFO_NULL'] = '1'
    r = host.run()
    assert r.returncode != 0
    assert host.report()['state'] == 'failed'
    assert host.report()['detail'].endswith('; rolled back')
    assert host.git('rev-parse', 'HEAD') == host.old
    assert host.launcher.is_symlink()
    assert host.plugin.read_text() == '# original plugin\n'


@pytest.fixture
def upgrade_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location('fleet_upgrade_test', ROOT / 'scripts/fleet_hermes_upgrade.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('failure', [AttributeError, TypeError, RuntimeError])
def test_r2_unexpected_exception_rolls_back(upgrade_module, tmp_path, failure):
    from types import SimpleNamespace
    u = upgrade_module.Upgrade.__new__(upgrade_module.Upgrade)
    u.args = SimpleNamespace(tabs_only=False)
    u.before = 'old'
    u.target_sha = 'new'
    u.tabs = []
    u.moved = []
    u.invoking = ''
    events = []
    for name in ('backup', 'preflight', 'download_installer', 'install_target', 'compat', 'services'):
        setattr(u, name, lambda: None)
    u.log = lambda detail: None
    def fail():
        raise failure('FAKE_SECRET_MUST_NOT_LEAK')
    u.smoke = fail
    u.rollback = lambda canary: events.append('rollback')
    with pytest.raises(upgrade_module.Refuse, match='; rolled back$') as error:
        u.execute()
    assert events == ['rollback']
    assert 'FAKE_SECRET' not in str(error.value)


@pytest.mark.parametrize('failure', [ValueError, KeyError, sqlite3.Error, TypeError])
def test_r2_rollback_exception_marked_incomplete(upgrade_module, failure):
    from types import SimpleNamespace
    u = upgrade_module.Upgrade.__new__(upgrade_module.Upgrade)
    u.args = SimpleNamespace(tabs_only=False)
    u.before = 'old'
    u.target_sha = 'new'
    for name in ('backup', 'preflight', 'download_installer', 'install_target', 'compat', 'services'):
        setattr(u, name, lambda: None)
    u.log = lambda detail: None
    def smoke():
        raise upgrade_module.Refuse('smoke test failed')
    def rollback(canary):
        raise failure('FAKE_SECRET_MUST_NOT_LEAK')
    u.smoke, u.rollback = smoke, rollback
    with pytest.raises(upgrade_module.Refuse, match='rollback incomplete') as error:
        u.execute()
    assert 'FAKE_SECRET' not in str(error.value)


@pytest.mark.parametrize('phase', ['construct', 'preflight'])
def test_r2_worker_exception_always_reports_failed(upgrade_module, monkeypatch, tmp_path, phase):
    directory = tmp_path / 'run'
    directory.mkdir()
    (directory / 'request.json').write_text(json.dumps({'target': 'v1.2.3'}))
    def fail(*args):
        raise TypeError('FAKE_SECRET_MUST_NOT_LEAK')
    if phase == 'construct':
        monkeypatch.setattr(upgrade_module.Upgrade, '__init__', fail)
    else:
        monkeypatch.setenv('HOME', str(tmp_path))
        monkeypatch.setattr(upgrade_module.Upgrade, 'preflight', fail)
    assert upgrade_module.worker(directory) == 1
    report = json.loads((directory / 'status.json').read_text())
    assert report['state'] == 'failed'
    assert 'TypeError' in report['detail']
    assert 'FAKE_SECRET' not in (directory / 'status.json').read_text() + (directory / 'run.log').read_text()


def test_r2_tag_failure_never_restarts_services(host):
    host.env['TEST_LSREMOTE_FAIL'] = '1'
    assert host.run().returncode != 0
    assert host.report()['state'] == 'failed'
    assert not host.calls('systemctl')
    assert not host.calls('installer')
    assert host.git('rev-parse', 'HEAD') == host.old


def test_r2_dry_run_shows_resolved_sha(host):
    r = host.run('--dry-run')
    assert r.returncode == 0, r.stderr
    assert host.new in r.stdout


def test_r2_closed_pane_does_not_strand_invoker(host):
    data = json.loads((host.tmp / 'state.json').read_text())
    data['panes'][1]['shell'] = False
    host.state(**data)
    host.env['TEST_CLOSED_PANE'] = '1'
    assert host.run().returncode != 0
    assert host.runs() == ['w1:p1', 'w1:p3']
    assert host.report()['state'] == 'failed'
    assert 'w1:p2' in host.report()['detail']
    assert host.git('rev-parse', 'HEAD') == host.new


def test_r2_busy_race_is_requeued(host):
    data = json.loads((host.tmp / 'state.json').read_text())
    data['panes'][1]['shell'] = False
    host.state(**data)
    host.env['TEST_BUSY_RACE'] = '1'
    r = host.run()
    assert r.returncode == 0, host.logs()
    assert host.runs() == ['w1:p1', 'w1:p2', 'w1:p3']


def test_r2_new_unledgered_pane_does_not_block_original_tabs(host):
    host.env['TEST_NEW_PANE'] = '1'
    r = host.run()
    assert r.returncode == 0, host.logs()
    assert host.runs() == ['w1:p1', 'w1:p2', 'w1:p3']


def test_r2_torn_ledger_read_is_retried(host, upgrade_module, monkeypatch):
    from types import SimpleNamespace
    u = upgrade_module.Upgrade.__new__(upgrade_module.Upgrade)
    u.ledger, u.poll = host.ledger, 0.001
    u.herdr = lambda *args: {'panes': json.loads((host.tmp / 'state.json').read_text())['panes']}
    read = Path.read_text
    attempts = []
    def torn(path, *args, **kwargs):
        if path == host.ledger:
            attempts.append(1)
            if len(attempts) == 1: return '{'
        return read(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', torn)
    assert len(u.read_tabs()) == 3
    assert len(attempts) == 2


def test_r2_smoke_rejects_wrapped_prompt_and_title(host):
    host.env['TEST_SMOKE_ECHO'] = '1'
    assert host.run().returncode != 0
    assert host.report()['detail'].endswith('; rolled back')
    assert host.git('rev-parse', 'HEAD') == host.old
    assert not host.runs()


def test_r2_installer_download_is_pinned(host):
    assert host.run().returncode == 0
    assert host.calls('curl')[0][-1] == (
        'https://raw.githubusercontent.com/NousResearch/hermes-agent/' + host.new + '/scripts/install.sh')


@pytest.mark.parametrize('scope', ['local', 'global'])
def test_r2_git_url_rewrites_refuse_before_writes(host, scope):
    if scope == 'local': host.git('config', 'url.https://fork.invalid/.insteadOf', 'https://github.com/')
    else:
        config = host.home / '.gitconfig'
        config.write_text('[url "https://fork.invalid/"]\n    insteadOf = https://github.com/\n')
        host.env['GIT_CONFIG_GLOBAL'] = str(config)
    before = fingerprint(host.home)
    r = host.run('--dry-run')
    assert r.returncode != 0 and 'LOCAL BUILD' in r.stderr
    assert fingerprint(host.home) == before
    assert not any('ls-remote' in c for c in host.calls('git'))


def test_r2_snapshot_keeps_nested_tools_and_caches(host):
    names = ['tools', 'cache', 'hermes-agent', 'installs', 'image_cache', 'audio_cache']
    for name in names:
        path = host.hh / 'skills/example' / name
        path.mkdir(parents=True)
        (path / 'keep').write_text('recovery content')
    assert host.run().returncode == 0
    backup = next((host.home / 'hermes-backups').glob('fleet-hermes-*'))
    for name in names:
        assert (backup / 'home/skills/example' / name / 'keep').read_text() == 'recovery content'


def test_r2_rollback_restores_whole_plugin_directory(host):
    (host.plugin.parent / 'helper.py').write_text('original helper')
    (host.plugin.parent / 'old.py').write_text('original old')
    host.env.update(TEST_PLUGIN_SIBLINGS='1', TEST_SMOKE_FAIL='1')
    assert host.run().returncode != 0
    assert host.report()['detail'].endswith('; rolled back')
    assert (host.plugin.parent / 'helper.py').read_text() == 'original helper'
    assert (host.plugin.parent / 'old.py').read_text() == 'original old'
    assert not (host.plugin.parent / 'new.py').exists()


def test_r2_tabs_only_does_not_require_local_tag(host):
    host.git('checkout', '--detach', host.new)
    host.git('tag', '-d', 'v0.23.5')
    r = host.run('--tabs-only')
    assert r.returncode == 0, r.stderr
    assert host.runs() == ['w1:p1', 'w1:p2', 'w1:p3']
    assert not any(c[0] in {'installer', 'curl', 'rsync', 'systemctl'} for c in host.calls())


def test_r2_ambiguous_first_canary_tries_another(host):
    with sqlite3.connect(str(host.hh / 'state.db')) as db:
        db.execute("update sessions set end_reason='compression' where id=?", (SID,))
        for child in ['20261128_150000_123abc', '20261128_150001_123abc']:
            db.execute('insert into sessions values (?, null, ?, 2)', (child, SID))
    assert host.run().returncode != 0  # Ambiguous pane remains incomplete, others move.
    assert host.runs() == ['w1:p2', 'w1:p3']
    assert host.git('rev-parse', 'HEAD') == host.new
    assert 'w1:p1' in host.report()['detail']
    assert 'rolled back' not in host.report()['detail']


@pytest.mark.parametrize('failure', [False, True])
def test_r2_launchd_worker_unloads_on_exit(host, failure):
    host.env['TEST_OS'] = 'Darwin'
    if failure: host.env['TEST_SMOKE_FAIL'] = '1'
    r = host.run()
    assert (r.returncode != 0) == failure
    job = plistlib.loads((host.tmp / 'job.plist').read_bytes())
    assert ['launchctl', 'bootout', 'gui/%d/%s' % (os.getuid(), job['Label'])] in host.calls()
    assert host.report()['state'] == ('failed' if failure else 'complete')


RUNTIME_ENV_SENTINELS = {
    'LC_CTYPE': 'mac3-injected-locale-must-not-leak',
    '__CF_USER_TEXT_ENCODING': '0xDEADBEEF:0:0',
}


def clean_interpreter_environment():
    # Match the worker's interpreter, startup flags and SITE imports. No parent,
    # fixture or submitted variables can become evidence for a runtime addition.
    return json.loads(subprocess.check_output([
        sys.executable, '-B', '-c',
        'import json, os, pathlib, signal, sys, time; print(json.dumps(dict(os.environ)))',
    ], env={}, text=True, timeout=10))


def assert_detached_environment(env, submitted, expected, baseline):
    # Submission must match the independent whitelist, even for runtime keys.
    assert submitted == expected
    runtime_keys = {'LC_CTYPE'}
    if sys.platform == 'darwin':  # Native runtime, never the fixture's TEST_OS.
        runtime_keys.add('__CF_USER_TEXT_ENCODING')
    assert baseline.keys() <= runtime_keys
    assert not set(RUNTIME_ENV_SENTINELS.values()) & (set(env.values()) | set(baseline.values()))
    # Require evidence and exact values for additions; preserve every job value.
    assert env == dict(expected, **baseline)


@pytest.mark.parametrize('osname', ['Linux', 'Darwin'])
def test_r2_detached_fake_environment_is_whitelisted(host, osname):
    host.env.update(TEST_OS=osname, FAKE_SECRET_MUST_NOT_LEAK='private',
                    LANG='C', TERM='xterm', SSH_AUTH_SOCK='/not/a/socket', PROVIDER_KEY='private')
    host.env.update(RUNTIME_ENV_SENTINELS)
    baseline = clean_interpreter_environment()
    assert host.run().returncode == 0
    env = json.loads((host.tmp / 'worker-env.json').read_text())
    assert not {'FAKE_SECRET_MUST_NOT_LEAK', 'LANG', 'TERM', 'SSH_AUTH_SOCK', 'PROVIDER_KEY',
                'TEST_ROOT', 'PYTHONPATH', 'REAL_GIT', 'TEST_OS'} & env.keys()
    expected = {key: host.env[key] for key in (
        'HOME', 'PATH', 'HERDR_PANE_ID', 'HERDR_SESSION', 'FLEET_HERMES_IDLE_TIMEOUT',
        'FLEET_HERMES_READY_TIMEOUT', 'FLEET_HERMES_POLL_INTERVAL')}
    expected['HERMES_HOME'] = str(host.hh)
    if osname == 'Darwin':
        job = plistlib.loads((host.tmp / 'job.plist').read_bytes())
        assert_detached_environment(env, job['EnvironmentVariables'], expected, baseline)
        command = job['ProgramArguments']
    else:
        expected.update(XDG_RUNTIME_DIR='/run/user/%d' % os.getuid(),
                        DBUS_SESSION_BUS_ADDRESS='unix:path=/run/user/%d/bus' % os.getuid())
        call = host.calls('systemd-run')[0]
        command = call[call.index('--') + 1:]
    assert command[:2] == ['/usr/bin/env', '-i']
    submitted = {}
    index = 2
    while '=' in command[index]:
        key, value = command[index].split('=', 1)
        assert key not in submitted
        submitted[key] = value
        index += 1
    assert command[index:index + 2] == [sys.executable, '-B']
    assert_detached_environment(env, submitted, expected, baseline)
    assert env['HOME'] == str(host.home)
    assert 'FAKE_SECRET_MUST_NOT_LEAK' not in host.logs()


def test_mac3_clean_interpreter_baseline_excludes_parent_sentinels(monkeypatch):
    for key, value in dict(RUNTIME_ENV_SENTINELS, PROVIDER_KEY='private', TEST_OS='Darwin').items():
        monkeypatch.setenv(key, value)
    baseline = clean_interpreter_environment()
    assert_detached_environment(baseline, {}, {}, baseline)


@pytest.mark.parametrize('native_platform, baseline', [
    ('linux', {}),
    ('linux', {'LC_CTYPE': 'C.UTF-8'}),
    ('darwin', {}),
    ('darwin', {'LC_CTYPE': 'UTF-8'}),
    ('darwin', {'LC_CTYPE': 'UTF-8', '__CF_USER_TEXT_ENCODING': '0x1F5:0:0'}),
])
def test_mac3_runtime_additions_require_native_baseline(monkeypatch, native_platform, baseline):
    monkeypatch.setattr(sys, 'platform', native_platform)
    expected = {'HOME': '/fixture/home', 'PATH': '/fixture/bin'}
    assert_detached_environment(dict(expected, **baseline), dict(expected), expected, baseline)


@pytest.mark.parametrize('native_platform', ['linux', 'darwin'])
@pytest.mark.parametrize('target, key, value', [
    ('env', 'PROVIDER_KEY', 'private'),
    ('env', 'LC_CTYPE', RUNTIME_ENV_SENTINELS['LC_CTYPE']),
    ('env', 'LC_CTYPE', 'unproven-locale-value'),
    ('env', '__CF_USER_TEXT_ENCODING', RUNTIME_ENV_SENTINELS['__CF_USER_TEXT_ENCODING']),
    ('env', '__CF_USER_TEXT_ENCODING', 'unproven-runtime-value'),
    ('env', 'HOME', '/changed/home'),
    ('env', 'HOME', None),
    ('submitted', 'LC_CTYPE', 'UTF-8'),
    ('submitted', '__CF_USER_TEXT_ENCODING', '0x1F5:0:0'),
    ('submitted', 'PROVIDER_KEY', 'private'),
    ('submitted', 'HOME', '/changed/home'),
    ('submitted', 'HOME', None),
    ('baseline', 'LC_CTYPE', RUNTIME_ENV_SENTINELS['LC_CTYPE']),
    ('baseline', '__CF_USER_TEXT_ENCODING', RUNTIME_ENV_SENTINELS['__CF_USER_TEXT_ENCODING']),
    ('baseline', 'PROVIDER_KEY', 'private'),
])
def test_mac3_environment_rejects_leaks_and_changed_values(monkeypatch, native_platform,
                                                        target, key, value):
    monkeypatch.setattr(sys, 'platform', native_platform)
    expected = {'HOME': '/fixture/home', 'PATH': '/fixture/bin'}
    baseline = {'LC_CTYPE': 'UTF-8'}
    if native_platform == 'darwin': baseline['__CF_USER_TEXT_ENCODING'] = '0x1F5:0:0'
    env, submitted = dict(expected, **baseline), dict(expected)
    changed = {'env': env, 'submitted': submitted, 'baseline': baseline}[target]
    if value is None:
        del changed[key]
    else:
        changed[key] = value
    if target == 'baseline': env[key] = value  # Even matching poisoned evidence must fail.
    with pytest.raises(AssertionError):
        assert_detached_environment(env, submitted, expected, baseline)


@pytest.mark.parametrize('native_platform', ['linux', 'darwin'])
def test_mac3_cf_encoding_requires_native_darwin_and_observed_value(monkeypatch, native_platform):
    monkeypatch.setattr(sys, 'platform', native_platform)
    monkeypatch.setenv('TEST_OS', 'Darwin')
    env = {'__CF_USER_TEXT_ENCODING': '0x1F5:0:0'}
    # Darwin without clean evidence, or Linux even with matching evidence.
    baseline = {} if native_platform == 'darwin' else dict(env)
    with pytest.raises(AssertionError):
        assert_detached_environment(env, {}, {}, baseline)


def test_r2_documented_lock_scope_and_backup_retention():
    doc = (ROOT / 'docs/fleet-hermes-upgrade.md').read_text()
    assert 'per-user advisory lock' in doc
    assert 'never pruned automatically' in doc


def test_r2_launchd_command_clears_manager_environment(host):
    host.env['TEST_OS'] = 'Darwin'
    assert host.run().returncode == 0
    job = plistlib.loads((host.tmp / 'job.plist').read_bytes())
    assert job['ProgramArguments'][:2] == ['/usr/bin/env', '-i']


@pytest.mark.parametrize('osname', ['Linux', 'Darwin'])
def test_ci2_rollback_restores_equal_size_and_mtime_contents(host, osname):
    payload = host.install / '.hermes/payload'
    payload.write_text('old payload')
    host.env.update(TEST_OS=osname, TEST_PLUGIN_DRIFT='1', TEST_ROLLBACK_COLLISION='1')
    result = host.run()
    assert result.returncode != 0
    assert json.loads((host.tmp / 'collisions.json').read_text()) == [
        '.git/HEAD', 'tracked', '.hermes/payload']
    assert host.report()['state'] == 'failed'
    assert host.report()['detail'] == 'herdr plugin changed; compat review required; rolled back'
    assert host.git('rev-parse', 'HEAD') == host.old
    assert (host.install / 'tracked').read_text() == 'old'
    assert payload.read_text() == 'old payload'
    assert not (host.install / '.hermes/installer-added').exists()
    assert host.launcher.is_symlink()
    assert host.plugin.read_text() == '# original plugin\n'
    assert (host.hh / 'config.yaml').read_text() == 'original config\n'
    assert (host.home / '.zshrc').read_text() == 'original rc\n'
    assert not (host.home / '.zprofile').exists()
    assert not host.runs() and not host.calls('killpg')


@pytest.mark.parametrize('failure', ['fail', 'noop'])
def test_ci2_failed_install_restore_never_claims_rollback_or_restarts(host, failure):
    host.env.update(TEST_PLUGIN_DRIFT='1', TEST_ROLLBACK_RSYNC=failure)
    result = host.run()
    assert result.returncode != 0
    assert host.report()['state'] == 'failed'
    assert 'rollback incomplete' in host.report()['detail']
    assert 'rolled back' not in host.report()['detail']
    assert 'rollback complete' not in host.logs()
    assert host.git('rev-parse', 'HEAD') == host.new
    assert not host.calls('systemctl')
    assert not host.runs() and not host.calls('killpg')


@pytest.mark.parametrize('osname', ['Linux', 'Darwin'])
def test_ci2_rsync_local_peer_bypasses_fixture_shim(host, osname):
    # Model a local rsync that starts its receiver by looking up "rsync" in PATH.
    # The receiver's final arguments are ".", destination, unlike a client copy.
    # Keep the real rsync transfer so archive/exclude/delete behavior is exercised.
    peer = host.tmp / 'native-bin/rsync'
    executable(peer, '#!%s\n' % sys.executable + '''import json, os, pathlib, sys
root = pathlib.Path(%r)
real_rsync = %r
args = sys.argv[1:]
request = root / 'rsync-request.json'
if '--server' not in args:
    assert all(pathlib.Path(p).resolve().is_relative_to(root) for p in args[-2:])
    request.write_text(json.dumps(args))
    os.execvp('rsync', ['rsync', '--server', '.', args[-1]])
original = json.loads(request.read_text())
assert args == ['--server', '.', original[-1]]
with (root / 'rsync-peers').open('a') as stream:
    stream.write('receiver\\n')
env = dict(os.environ, PATH=str(pathlib.Path(real_rsync).parent) + os.pathsep + os.defpath)
os.execve(real_rsync, [real_rsync] + original, env)
''' % (str(host.tmp), REAL_RSYNC))
    host.env.update(TEST_OS=osname, REAL_RSYNC=str(peer), TEST_PLUGIN_DRIFT='1')
    result = host.run()
    assert result.returncode != 0
    assert host.report()['detail'] == 'herdr plugin changed; compat review required; rolled back', host.logs()
    assert (host.tmp / 'rsync-peers').read_text().splitlines() == ['receiver'] * 3
    assert len(host.calls('rsync')) == 3  # Two snapshots, one restore; no shim recursion.
    assert host.git('rev-parse', 'HEAD') == host.old
    assert not host.runs() and not host.calls('killpg')
