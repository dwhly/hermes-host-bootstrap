#!/usr/bin/env python3
"""Detached, local-host Hermes upgrades. See docs/fleet-hermes-upgrade.md.

No shell evaluation of launcher bodies, no raw subprocess output in logs, and
no runtime invocation during preflight (even --version can repair an install).
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import uuid

OFFICIAL = "https://github.com/NousResearch/hermes-agent.git"
INSTALLER = "https://raw.githubusercontent.com/NousResearch/hermes-agent/{sha}/scripts/install.sh"
SID = re.compile(r"(?:\d{8}_\d{6}_[0-9a-f]{6}|local-[0-9a-f]{64})\Z")
PANE = re.compile(r"[A-Za-z0-9_-]+:p[A-Za-z0-9_-]+\Z")
SHELLS = {"sh", "bash", "zsh", "dash", "fish", "ksh", "tcsh", "csh"}
PASSTHROUGH = ["HERDR_ENV", "HERDR_PANE_ID", "HERDR_TAB_ID", "HERDR_WORKSPACE_ID",
               "HERDR_SESSION", "HERDR_SOCKET_PATH", "HERDR_BIN_PATH"]


class Refuse(Exception):
    pass


class Busy(Refuse):
    """A pane changed state before any signal; retry within the idle deadline."""


def write_status(directory, target, moved, state, detail):
    data = {"state": state, "detail": detail, "target": target, "resumed": moved}
    temp = directory / "status.json.tmp"
    temp.write_text(json.dumps(data, indent=2) + "\n")
    temp.replace(directory / "status.json")
    log(directory, state + ": " + detail)


def log(directory, message):
    line = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + message
    with (directory / "run.log").open("a") as stream:
        stream.write(line + "\n")


def call(args, env, timeout=60, check=True):
    """Capture both streams; errors deliberately never repeat possibly secret output."""
    try:
        with subprocess.Popen([str(a) for a in args], env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              start_new_session=True) as child:
            try:
                output, _ = child.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                # Installer descendants must stop before rollback can restore files.
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.communicate()
                raise Refuse("command timed out: " + Path(str(args[0])).name)
    except OSError:
        raise Refuse("cannot execute: " + Path(str(args[0])).name)
    if check and child.returncode:
        raise Refuse("command failed: %s (exit %d)" % (Path(str(args[0])).name, child.returncode))
    return subprocess.CompletedProcess(args, child.returncode, output.decode(errors="replace"))


def git(install, env, *args, **kwargs):
    return call(["git", "--no-replace-objects", "-c", "core.fsmonitor=false",
                 "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
                 "-C", install, *args], env, **kwargs)


def launcher_body(path):
    source = path.read_text()
    # The official shim is a single exec with one shell-quoted Python body.
    lines = source.splitlines(keepends=True)
    if not lines or not lines[0].startswith("#!"):
        raise Refuse("unrecognised official launcher")
    try:
        parts = shlex.split("".join(lines[1:]))
    except ValueError:
        raise Refuse("unrecognised official launcher quoting")
    if len(parts) != 6 or parts[0] != "exec" or parts[2:4] != ["-I", "-c"] or parts[5] != "$@":
        raise Refuse("unrecognised official launcher; compat review required")
    if not Path(parts[1]).is_absolute() or not os.access(parts[1], os.X_OK):
        raise Refuse("official launcher Python is unavailable")
    return parts[1], parts[4]


def discover(home, hh):
    lb = home / ".local/bin/hermes"
    if not lb.is_file():
        raise Refuse("existing ~/.local/bin/hermes launcher is required")
    explicit = os.environ.get("HERMES_INSTALL_DIR")
    if explicit:
        install = Path(explicit).expanduser().resolve()
    else:
        resolved = lb.resolve()
        candidates = [p for p in resolved.parents if (p / ".git").exists() and
                      any(resolved == p / suffix for suffix in (
                          ".hermes/bin/hermes", ".venv/bin/hermes", "hermes_cli/main.py", "cli.py"))][:1]
        if not candidates:
            source = lb.read_text()
            try:
                _, source = launcher_body(lb)
            except Refuse:
                pass
            # Supports the official shim and the fleet Python file launcher.
            for value in re.findall(r"sys\.path\.insert\(0,\s*(['\"])(.*?)\1\)", source):
                path = Path(value[1])
                if path.is_absolute() and (path / ".git").exists():
                    candidates.append(path)
        if not candidates:
            candidates = [p for p in (hh / "hermes-agent", Path("/usr/local/lib/hermes-agent"))
                          if (p / ".git").exists()]
        candidates = list(dict.fromkeys(p.resolve() for p in candidates))
        if len(candidates) != 1:
            raise Refuse("cannot identify one existing install; set HERMES_INSTALL_DIR")
        install = candidates[0]
    if not (install / ".git").is_dir():
        raise Refuse("LOCAL BUILD: install must be an independent upstream checkout")
    if not hh.is_dir() or not (hh / "state.db").is_file():
        raise Refuse("existing HERMES_HOME and state.db are required")
    if install == hh or hh.is_relative_to(install):
        raise Refuse("install must not contain HERMES_HOME")
    return install, lb


class Upgrade:
    def __init__(self, args):
        self.args = args
        self.home = Path.home().resolve()
        self.hh = Path(os.environ.get("HERMES_HOME", str(self.home / ".hermes"))).expanduser().resolve()
        self.env = dict(os.environ, HERMES_HOME=str(self.hh), GIT_OPTIONAL_LOCKS="0",
                        GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", PYTHONDONTWRITEBYTECODE="1")
        # Never let a parent agent's runtime or Git location redirect this upgrade.
        for key in list(self.env):
            if key in ("HERMES_TUI_DIR", "HERMES_REPO_URL", "PYTHONHOME") or key.startswith("GIT_DIR") or key in (
                    "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
                self.env.pop(key, None)
        self.session = self.env.get("HERDR_SESSION") or "ws"
        if not re.fullmatch(r"[A-Za-z0-9_-]+", self.session):
            raise Refuse("invalid herdr session name")
        self.invoking = self.env.get("HERDR_PANE_ID", "")
        state = Path(self.env.get("HMW_STATE_DIR", str(self.hh / "hmw")))
        self.ledger = state / (self.session + ".ledger.json")
        self.idle_timeout = self.duration("IDLE_TIMEOUT", 2700)
        self.ready_timeout = self.duration("READY_TIMEOUT", 120)
        self.poll = self.duration("POLL_INTERVAL", 5)
        self.run_dir = None
        self.moved = []

    def duration(self, name, default):
        value = float(os.environ.get("FLEET_HERMES_" + name, default))
        if not 0 < value <= 86400:
            raise Refuse("invalid timeout setting")
        return value

    def herdr(self, *args):
        out = call(["herdr", "--session", self.session, *args], self.env).stdout
        try:
            result = json.loads(out)["result"]
        except (ValueError, KeyError, TypeError):
            raise Refuse("herdr returned invalid JSON")
        if not isinstance(result, dict):
            raise Refuse("herdr returned an invalid result")
        return result

    def policy(self):
        policy = self.home / ".config/fleet-update"
        for marker in ("preserve-hermes-config", "modules-attended"):
            if os.path.lexists(str(policy / marker)) and (marker != "modules-attended" or not self.args.attended):
                raise Refuse("refused by " + marker + ("; use --attended" if marker == "modules-attended" else ""))

    def preflight(self):
        self.policy()  # Before even uname, git, herdr, mkdir or a lock.
        self.install, self.lb = discover(self.home, self.hh)
        origin = git(self.install, self.env, "config", "--get", "remote.origin.url").stdout.strip()
        if origin.rstrip("/") not in (OFFICIAL, OFFICIAL[:-4], "git@github.com:NousResearch/hermes-agent.git",
                                     "ssh://git@github.com/NousResearch/hermes-agent.git"):
            raise Refuse("LOCAL BUILD: origin is not upstream Hermes")
        rewrites = git(self.install, self.env, "config", "--get-regexp", r"^url\.", check=False)
        if rewrites.returncode != 1:
            raise Refuse("LOCAL BUILD: Git URL configuration must be reviewed/removed")
        if git(self.install, self.env, "status", "--porcelain", "--untracked-files=all").stdout.strip():
            raise Refuse("LOCAL BUILD: dirty install (including staged or untracked files)")
        flags = git(self.install, self.env, "ls-files", "-v", "-z").stdout.split("\0")
        if any(row and (row[0].islower() or row[0] == "S") for row in flags):
            raise Refuse("LOCAL BUILD: assume-unchanged/skip-worktree files hide local edits")
        self.before = git(self.install, self.env, "rev-parse", "HEAD").stdout.strip()
        self.target_sha = self.resolve_target()
        refs = git(self.install, self.env, "for-each-ref", "--format=%(objectname)", "refs/remotes/origin").stdout.split()
        upstream = any(git(self.install, self.env, "merge-base", "--is-ancestor", self.before, ref,
                           check=False).returncode == 0 for ref in set(refs))
        upstream = upstream or self.before == self.target_sha
        if not upstream:
            # Stable releases may be cut off main. Verify such a tag against the
            # official remote without fetching or trusting a locally created tag.
            tags = git(self.install, self.env, "tag", "--points-at", "HEAD").stdout.splitlines()
            tags = [tag for tag in tags if re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag)]
            if tags:
                names = ["refs/tags/" + tag + suffix for tag in tags for suffix in ("", "^{}")]
                remote = git(self.install, self.env, "ls-remote", OFFICIAL, *names, check=False)
                values = dict(line.split()[::-1] for line in remote.stdout.splitlines() if len(line.split()) == 2)
                upstream = remote.returncode == 0 and any(
                    values.get("refs/tags/" + tag + "^{}", values.get("refs/tags/" + tag)) == self.before for tag in tags)
        if not upstream:
            raise Refuse("LOCAL BUILD: non-upstream commits, or missing upstream ancestry evidence")
        if self.args.tabs_only:
            if self.target_sha != self.before:
                raise Refuse("--tabs-only requires HEAD to equal the upstream target")
        self.osname = call(["uname", "-s"], self.env).stdout.strip()
        if self.osname not in ("Linux", "Darwin"):
            raise Refuse("only Linux and macOS are supported")
        if self.osname == "Linux":
            self.env.setdefault("XDG_RUNTIME_DIR", "/run/user/%d" % os.getuid())
            self.env.setdefault("DBUS_SESSION_BUS_ADDRESS", "unix:path=" + self.env["XDG_RUNTIME_DIR"] + "/bus")
        required = ["herdr", "systemd-run" if self.osname == "Linux" else "launchctl"]
        if not self.args.tabs_only:
            required += ["rsync", "curl", "bash"]
            if self.osname == "Linux": required.append("systemctl")
        if any(shutil.which(cmd, path=self.env.get("PATH")) is None for cmd in required):
            raise Refuse("missing upgrade prerequisite")
        self.tabs = self.read_tabs()
        if self.invoking and self.invoking not in [p["pane_id"] for p in self.tabs]:
            raise Refuse("invoking pane has no verified ledger session")
        return self

    def read_tabs(self, scope=None):
        for attempt in range(3):
            try:
                entries = json.loads(self.ledger.read_text())["entries"]
                if not isinstance(entries, list): raise ValueError()
                break
            except (OSError, ValueError, KeyError, TypeError):
                if attempt == 2: raise Refuse("readable tab ledger is required")
                time.sleep(self.poll)
        live = {p["pane_id"]: p for p in self.herdr("pane", "list")["panes"]}
        rows = {}
        for entry in entries:
            for pane in entry.get("panes", []):
                pid, sid = pane.get("pane_id"), pane.get("session_id")
                if pid not in live or not sid:
                    continue
                if not PANE.fullmatch(pid) or not SID.fullmatch(sid):
                    raise Refuse("invalid ledger pane or session ID")
                if (pane.get("sid_source") or "").replace("(kept)", "") not in ("lease", "herdr-verified"):
                    raise Refuse("unverified ledger session; refresh/review the ledger first")
                if entry.get("live_tab_id") and live[pid].get("tab_id") != entry["live_tab_id"]:
                    raise Refuse("ledger pane belongs to a different tab")
                if pid in rows and rows[pid]["session_id"] != sid:
                    raise Refuse("conflicting ledger sessions for one pane")
                rows[pid] = {"pane_id": pid, "session_id": sid}
        for pid, pane in live.items():
            if pane.get("agent") == "hermes" and pid not in rows and (scope is None or pid in scope):
                raise Refuse("live Hermes pane has no verified ledger session")
        sids = [row["session_id"] for row in rows.values()]
        if len(sids) != len(set(sids)):
            raise Refuse("ledger attaches one session to multiple panes; resolve before upgrade")
        return list(rows.values())

    def plan(self):
        print("Target %s; channel stable; install %s; home %s" % (self.args.target, self.install, self.hh))
        print("Verified upstream commit: " + self.target_sha)
        print("Detached worker: " + ("systemd user unit, KillMode=process" if self.osname == "Linux"
                                      else "launchd job, AbandonProcessGroup=true"))
        if not self.args.tabs_only:
            print("Plan: online state.db backup; home rsync with excludes; install copy; launcher/config/rc backup")
            print("Official installer --channel stable --commit <verified target SHA> --dir <existing install> --hermes-home <existing home>")
            print("Apply herdr launcher/plugin compatibility fixes; restart gateway + dashboard; whole-output smoke test")
            print("Auto-rollback installation/configuration on installer, compat, service, smoke or canary failure")
        else:
            print("Plan: tabs-only; smoke test installed target, then resume tabs")
        print("One idle canary; remaining tabs after idle; invoking pane last: " + (self.invoking or "none"))
        print("Ledger panes: " + ", ".join(p["pane_id"] for p in self.tabs))
        print("Busy/unknown panes are left untouched after the wait limit; incomplete runs exit nonzero")

    def log(self, message):
        log(self.run_dir, message)

    def status(self, state, detail):
        write_status(self.run_dir, self.args.target, self.moved, state, detail)

    def submit(self):
        os.umask(0o077)
        state = self.home / ".local/state/fleet-hermes-upgrade"
        state.mkdir(parents=True, exist_ok=True)
        self.run_dir = state / (time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:8])
        self.run_dir.mkdir(mode=0o700)
        # Copy the worker so later bootstrap syncs cannot replace its code mid-run.
        worker = self.run_dir / "worker.py"
        shutil.copy2(Path(__file__).resolve(), worker)
        (self.run_dir / "request.json").write_text(json.dumps({
            "target": self.args.target, "tabs_only": self.args.tabs_only, "attended": self.args.attended,
            "before": self.before, "install": str(self.install), "home": str(self.hh),
            "target_sha": self.target_sha}))
        self.status("queued", "waiting for detached worker")
        argv = [sys.executable, "-B", str(worker), "--worker", str(self.run_dir)]
        # Explicit whitelist: never serialize provider credentials into jobs/plists.
        keys = ["HOME", "PATH", "HERMES_HOME", "HERMES_INSTALL_DIR", "HMW_STATE_DIR",
                "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", *PASSTHROUGH,
                "FLEET_HERMES_IDLE_TIMEOUT", "FLEET_HERMES_READY_TIMEOUT", "FLEET_HERMES_POLL_INTERVAL"]
        job_env = {k: self.env[k] for k in keys if k in self.env}
        command = ["/usr/bin/env", "-i", *[k + "=" + v for k, v in job_env.items()], *argv]
        label = "fleet-hermes-upgrade-" + self.run_dir.name
        try:
            if self.osname == "Linux":
                call(["systemd-run", "--user", "--unit=" + label, "--collect", "--property=KillMode=process",
                      "--", *command], self.env)
            else:
                plist = {"Label": "com.hermes." + label, "ProgramArguments": command,
                         "EnvironmentVariables": job_env, "RunAtLoad": True, "KeepAlive": False,
                         "AbandonProcessGroup": True, "ProcessType": "Background",
                         "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null"}
                path = self.run_dir / "job.plist"
                path.write_bytes(plistlib.dumps(plist))
                call(["launchctl", "bootstrap", "gui/%d" % os.getuid(), path], self.env)
        except Refuse:
            # A synchronous test manager may already have written the worker result.
            if json.loads((self.run_dir / "status.json").read_text())["state"] == "queued":
                self.status("failed", "could not start detached worker")
            raise
        print("Queued upgrade. Result: " + str(self.run_dir / "status.json"))
        print("Progress: " + str(self.run_dir / "run.log"))

    def backup(self):
        self.backup_dir = self.home / "hermes-backups" / ("fleet-hermes-" + self.run_dir.name)
        self.backup_dir.mkdir(parents=True, mode=0o700)
        # Online backup includes committed WAL pages; never copy a live DB file.
        with sqlite3.connect((self.hh / "state.db").as_uri() + "?mode=ro", uri=True) as source:
            with sqlite3.connect(str(self.backup_dir / "state.db")) as dest:
                source.backup(dest)
                if dest.execute("pragma integrity_check").fetchone() != ("ok",):
                    raise Refuse("state.db backup failed integrity check")
        excludes = ["/hermes-agent", "/tools", "/installs", "/cache", "/image_cache", "/audio_cache", "*.sock", "/state.db*"]
        if self.install.is_relative_to(self.hh):
            excludes.append("/" + self.install.relative_to(self.hh).as_posix())
        call(["rsync", "-a", *["--exclude=" + p for p in excludes], str(self.hh) + "/",
              str(self.backup_dir / "home") + "/"], self.env, timeout=3600)
        call(["rsync", "-a", str(self.install) + "/", str(self.backup_dir / "install") + "/"], self.env, timeout=3600)
        if not (self.backup_dir / "install/.git/HEAD").is_file():
            raise Refuse("install backup is incomplete")
        sizes = {name: sum(p.stat().st_size for p in (self.backup_dir / name).rglob("*")
                           if p.is_file() and not p.is_symlink()) for name in ("install", "home")}
        if not all(sizes.values()):
            raise Refuse("empty home or install backup")
        paths = [self.lb, self.hh / "config.yaml", self.hh / "plugins/herdr-agent-state"]
        paths += [self.home / name for name in (".zshrc", ".zprofile", ".bashrc", ".profile")]
        paths += [self.home / ".config/systemd/user/hermes-gateway.service"]
        paths += list((self.home / "Library/LaunchAgents").glob("*hermes*gateway*.plist"))
        # Also record the default absent file so rollback removes an installer-created definition.
        paths += [self.home / "Library/LaunchAgents/com.hermes.gateway.plist"]
        # Config/rc files can point into a synced dotfiles checkout. Preserve the
        # link AND its original target, which config set/the installer may edit.
        paths += [path.resolve() for path in paths if path.is_symlink() and path.exists()]
        self.saved = []
        saved_dir = self.backup_dir / "files"
        saved_dir.mkdir()
        for i, path in enumerate(dict.fromkeys(paths)):
            saved = saved_dir / str(i)
            exists = os.path.lexists(str(path))
            if exists: self.copy_saved(path, saved)
            self.saved.append({"path": str(path), "saved": str(saved), "exists": exists})
        (self.backup_dir / "manifest.json").write_text(json.dumps({"before": self.before, "files": self.saved,
                                                                    "tabs": self.tabs, "bytes": sizes}, indent=2))
        self.log("backup verified; home bytes=%d; install bytes=%d" % (sizes["home"], sizes["install"]))

    def runtime(self, *args, timeout=120):
        env = dict(self.env)
        # The smoke chat and gateway are not the invoking tab's conversation.
        for key in PASSTHROUGH: env.pop(key, None)
        return call([self.lb, *args], env, timeout=timeout)

    @staticmethod
    def copy_saved(source, dest):
        source = Path(source)
        if source.is_dir() and not source.is_symlink():
            shutil.copytree(source, dest, symlinks=True)
        else:
            shutil.copy2(source, dest, follow_symlinks=False)

    def resolve_target(self):
        remote = git(self.install, self.env, "ls-remote", OFFICIAL,
                     "refs/tags/" + self.args.target, "refs/tags/" + self.args.target + "^{}").stdout
        refs = dict(line.split()[::-1] for line in remote.splitlines() if len(line.split()) == 2)
        sha = refs.get("refs/tags/" + self.args.target + "^{}", refs.get("refs/tags/" + self.args.target, ""))
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise Refuse("target tag is absent from upstream")
        return sha

    def download_installer(self):
        installer = self.run_dir / "install.sh"
        call(["curl", "--fail", "--silent", "--show-error", "--location", "--proto", "=https",
              "--proto-redir", "=https", "--max-time", "120", "-o", installer,
              INSTALLER.format(sha=self.target_sha)], self.env, timeout=130)

    def install_target(self):
        call(["bash", self.run_dir / "install.sh", "--channel", "stable", "--commit", self.target_sha, "--dir", self.install,
              "--hermes-home", self.hh, "--skip-setup", "--skip-browser", "--non-interactive"], self.env, timeout=3600)
        if git(self.install, self.env, "rev-parse", "HEAD").stdout.strip() != self.target_sha:
            raise Refuse("installer did not install the exact target tag")

    def compat(self):
        python, body = launcher_body(self.install / ".hermes/bin/hermes")
        launcher = "#!%s -I\n# FLEET-HERDR-LAUNCHER: generated from the official launcher\n" % python
        launcher += RESUME_REPORT + "\n" + body + "\n"
        compile(launcher, str(self.lb), "exec")
        tmp = self.lb.with_name("hermes.fleet-new")
        tmp.write_text(launcher)
        tmp.chmod(0o755)
        tmp.replace(self.lb)  # Replace a symlink; never write through to its target.
        call(["herdr", "integration", "install", "hermes"], self.env)
        plugin = self.hh / "plugins/herdr-agent-state/__init__.py"
        source = plugin.read_text()
        for old, new in PLUGIN_PATCHES:
            if source.count(old) != 1:
                raise Refuse("herdr plugin changed; compat review required")
            source = source.replace(old, new, 1)
        compile(source, str(plugin), "exec")
        plugin.write_text(source)
        self.runtime("config", "set", "telemetry.shared_metrics.enabled", "false")
        self.runtime("config", "set", "terminal.client_env_passthrough", json.dumps(PASSTHROUGH))

    def services(self):
        if self.osname == "Linux":
            call(["systemctl", "--user", "daemon-reload"], self.env)
            call(["systemctl", "--user", "restart", "hermes-gateway.service"], self.env)
            call(["systemctl", "--user", "is-active", "--quiet", "hermes-gateway.service"], self.env)
            unit = "hermes-dashboard-server.service"
            loaded = call(["systemctl", "--user", "show", "--property=LoadState", "--value", unit], self.env, check=False)
            scope = ["--user"] if loaded.returncode == 0 and loaded.stdout.strip() == "loaded" else []
            call(["systemctl", *scope, "restart", unit], self.env)
            call(["systemctl", *scope, "is-active", "--quiet", unit], self.env)
        else:
            # start refreshes stale launchd runtime definitions before restart.
            self.runtime("gateway", "start")
            self.runtime("gateway", "restart")
            call(["launchctl", "kickstart", "-k", "gui/%d/com.hermes.dashboard-server" % os.getuid()], self.env)
        status = self.runtime("gateway", "status").stdout.lower()
        if "incompatib" in status or "not running" in status or "✗" in status:
            raise Refuse("gateway runtime check failed")

    def smoke(self):
        left, right = "fleet-hermes-ok-" + uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]
        token = left + right
        prompt = "Reply with `%s` followed immediately by `%s`. Output only those characters, with no extra text." % (left, right)
        output = self.runtime("chat", "-q", prompt, timeout=180).stdout
        # The expected value never occurs in the prompt, even if it wraps or is echoed.
        if not any(token in line for line in output.splitlines()):
            raise Refuse("smoke test failed")
        self.log("smoke test passed")

    def process(self, pane):
        info = self.herdr("pane", "process-info", "--pane", pane).get("process_info")
        if not isinstance(info, dict): raise Refuse("herdr returned invalid process info")
        fg = info.get("foreground_processes", [])
        if not isinstance(fg, list) or any(not isinstance(p, dict) or not isinstance(p.get("name"), str) for p in fg):
            raise Refuse("herdr returned invalid foreground processes")
        return info

    def pane(self, pane):
        result = self.herdr("pane", "get", pane)
        result = result.get("pane", result)
        if not isinstance(result, dict): raise Refuse("herdr returned an invalid pane")
        return result

    def shell(self, info):
        fg = info.get("foreground_processes") or []
        return bool(fg) and all(Path(p.get("name", "")).name in SHELLS for p in fg)

    def idle(self, row):
        if self.shell(self.process(row["pane_id"])):
            return True  # memguard may leave a stale working agent_status at a shell.
        p = self.pane(row["pane_id"])
        status = p.get("agent_status")
        if status in ("working", "busy", "thinking", "running"):
            return False
        if status in ("idle", "ready", "waiting", "done"):
            return True
        return False

    def stop(self, pane):
        info = self.process(pane)
        if self.shell(info): return
        pg, sp = info.get("foreground_process_group_id"), info.get("shell_pid")
        fg = info.get("foreground_processes") or []
        names = [Path(p.get("name", "")).name for p in fg]
        if not any("hermes" in name for name in names):
            raise Refuse("pane foreground is not recognised as Hermes: " + pane)
        if (not isinstance(pg, int) or not isinstance(sp, int) or pg <= 1 or sp <= 1
                or pg == sp or pg == os.getpgrp()):
            raise Refuse("unsafe foreground process group: " + pane)
        # Recheck immediately before signalling; never type /exit or signal the shell.
        again = self.process(pane)
        if again.get("foreground_process_group_id") != pg or again.get("shell_pid") != sp:
            raise Refuse("pane process changed before termination: " + pane)
        os.killpg(pg, signal.SIGTERM)
        deadline = time.monotonic() + 30
        while not self.shell(self.process(pane)):
            if time.monotonic() >= deadline: raise Refuse("Hermes did not exit: " + pane)
            time.sleep(self.poll)

    def fresh_row(self, row):
        # Busy chats can compact while we wait: refresh the ledger's leased leaf SID.
        matches = [p for p in self.read_tabs(scope={row["pane_id"]}) if p["pane_id"] == row["pane_id"]]
        if len(matches) != 1: raise Refuse("pane disappeared from ledger")
        current = matches[0]
        # Follow only compression continuations, never unrelated child chats.
        sid = current["session_id"]
        seen = set()
        with sqlite3.connect((self.hh / "state.db").as_uri() + "?mode=ro", uri=True) as db:
            while sid not in seen:
                seen.add(sid)
                session = db.execute("select end_reason from sessions where id=?", (sid,)).fetchone()
                if session is None: raise Refuse("ledger session is absent from state.db")
                if session[0] != "compression": break
                children = db.execute("select id from sessions where parent_session_id=? order by started_at desc", (sid,)).fetchall()
                if len(children) != 1:
                    raise Refuse("compression continuation is missing or ambiguous")
                sid = children[0][0]
                if not SID.fullmatch(sid): raise Refuse("invalid compression session ID")
            else:
                raise Refuse("compression session cycle")
        current["session_id"] = sid
        return current

    def move(self, row, refresh=True):
        if refresh: row.update(self.fresh_row(row))
        pane = row["pane_id"]
        if refresh and not self.idle(row):
            raise Busy("pane became busy before termination: " + pane)
        self.stop(pane)
        command = "unset HERMES_TUI_DIR; NO_TMUX=1 HERMES_HOME=%s %s --resume %s" % (
            shlex.quote(str(self.hh)), shlex.quote(str(self.lb)), shlex.quote(row["session_id"]))
        call(["herdr", "--session", self.session, "pane", "run", pane, command], self.env)
        deadline = time.monotonic() + self.ready_timeout
        while True:
            output = call(["herdr", "--session", self.session, "pane", "read", pane,
                           "--source", "visible", "--lines", "4"], self.env).stdout
            if re.search(r"\bready\s+│", output) and not self.shell(self.process(pane)):
                reported = self.pane(pane)
                session = reported.get("agent_session") or {}
                if session.get("value") == row["session_id"]:
                    self.log("resumed " + pane)
                    return
            if time.monotonic() >= deadline: raise Refuse("canary/tab did not become ready: " + pane)
            time.sleep(self.poll)

    def rollback(self, canary):
        self.log("rollback started")
        stop_error = False
        if canary is not None:
            try: self.stop(canary["pane_id"])
            except Exception: stop_error = True
        # A fast failure can leave different bytes with identical sizes/mtimes,
        # including the fixed-width detached .git/HEAD. Do not use quick-check.
        call(["rsync", "-a", "--checksum", "--delete", str(self.backup_dir / "install") + "/", str(self.install) + "/"],
             self.env, timeout=3600)
        for record in self.saved:
            path = Path(record["path"])
            if path.is_dir() and not path.is_symlink(): shutil.rmtree(path)
            elif os.path.lexists(str(path)): path.unlink()
            if record["exists"]:
                path.parent.mkdir(parents=True, exist_ok=True)
                self.copy_saved(record["saved"], path)
        if git(self.install, self.env, "rev-parse", "HEAD").stdout.strip() != self.before:
            raise Refuse("restored install does not match the original commit")
        self.services()
        if stop_error: raise Refuse("could not stop failed canary for recovery")
        if canary is not None: self.move(canary, refresh=False)
        self.log("rollback complete; live database retained; recovery snapshot in backup")

    def execute(self):
        canary = None
        modified = False
        try:
            if not self.args.tabs_only:
                self.backup()
                before = self.before
                target = self.target_sha
                self.preflight()  # Long backups must not let newly dirty builds reach the installer.
                if self.before != before or self.target_sha != target:
                    raise Refuse("installation changed during backup")
                self.download_installer()
                modified = True
                self.log("installing target")
                self.install_target()
                self.compat()
                self.services()
            self.smoke()
            candidates = [p for p in self.tabs if p["pane_id"] != self.invoking] or list(self.tabs)
            if candidates:
                deadline = time.monotonic() + self.idle_timeout
                while canary is None:
                    for chosen in list(candidates):
                        if not self.idle(chosen): continue
                        try:
                            chosen.update(self.fresh_row(chosen))
                        except Refuse:
                            # No signal yet: an unsafe ledger/continuation excludes
                            # this candidate, but another pane may be a valid canary.
                            candidates.remove(chosen)
                            continue
                        if not self.idle(chosen): continue
                        # Mark canary only after a safe stop succeeds.
                        self.stop(chosen["pane_id"])
                        canary = chosen
                        self.move(canary, refresh=False)
                        self.moved.append(canary["pane_id"])
                        break
                    if canary is not None: break
                    if not candidates or time.monotonic() >= deadline:
                        raise Refuse("no safe idle canary before deadline")
                    time.sleep(self.poll)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, Refuse) else "upgrade failed (" + type(exc).__name__ + ")"
            if modified:
                try:
                    self.rollback(canary)
                except Exception:
                    raise Refuse(reason + "; rollback incomplete; use backup manifest for recovery")
                raise Refuse(reason + "; rolled back")
            raise Refuse(reason)
        # After a successful canary, failures leave a resumable partial rollout.
        # Rolling code back here would strand already-upgraded tabs.
        pending = [p for p in self.tabs if p["pane_id"] not in self.moved and p["pane_id"] != self.invoking]
        failed = self.rollout(pending)
        last = [p for p in self.tabs if p["pane_id"] == self.invoking and p["pane_id"] not in self.moved]
        failed += self.rollout(last)
        if failed: raise Refuse("incomplete; busy/failed panes: " + ", ".join(failed))

    def rollout(self, rows):
        pending = list(rows)
        deadline = time.monotonic() + self.idle_timeout
        failed = []
        while pending:
            for row in list(pending):
                try:
                    if not self.idle(row): continue
                    self.move(row)
                    self.moved.append(row["pane_id"])
                except Busy:
                    continue
                except Exception:
                    failed.append(row["pane_id"])
                pending.remove(row)
            if not pending or time.monotonic() >= deadline: break
            time.sleep(self.poll)
        failed += [p["pane_id"] for p in pending]
        return failed


RESUME_REPORT = '''def _fleet_herdr_report_resume():
    import os as _o, sys as _s, subprocess as _sp, time as _t
    if _o.environ.get("HERDR_ENV") != "1" or not _o.environ.get("HERDR_PANE_ID"):
        return
    a = _s.argv[1:]; sid = None
    for i, x in enumerate(a):
        if x in ("--resume", "-r") and i + 1 < len(a):
            sid = a[i + 1]
        elif x.startswith("--resume="):
            sid = x.split("=", 1)[1]
    if not sid or sid.startswith("-"):
        return
    try:
        _sp.run([_o.environ.get("HERDR_BIN_PATH") or "herdr", "pane", "report-agent-session",
                 _o.environ["HERDR_PANE_ID"], "--source", "herdr:hermes", "--agent", "hermes",
                 "--seq", str(_t.time_ns()), "--agent-session-id", sid, "--session-start-source", "resume"],
                timeout=2, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, check=False)
    except Exception:
        pass
_fleet_herdr_report_resume()
del _fleet_herdr_report_resume
'''

PLUGIN_PATCHES = [(
    '''def _pane_id() -> str | None:
    if os.environ.get("HERDR_ENV") != "1":
        return None
    return os.environ.get("HERDR_PANE_ID", "").strip() or None''',
    '''# FLEET-V023-PATCH: shared gateway needs the chat's client environment.
def _env(name: str, default: str = "") -> str:
    try:
        from agent.session_client_env import session_env
        value = session_env(name, "")
        if value:
            return value
    except Exception:
        pass
    return os.environ.get(name, default)


def _pane_id() -> str | None:
    if _env("HERDR_ENV") != "1":
        return None
    return _env("HERDR_PANE_ID").strip() or None'''), (
    'os.environ.get("HERDR_BIN_PATH") or "herdr"', '_env("HERDR_BIN_PATH") or "herdr"'), (
    '        kwargs = {"timeout": 1, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}',
    '''        env = dict(os.environ)
        for name in ("HERDR_ENV", "HERDR_PANE_ID", "HERDR_SESSION", "HERDR_SOCKET_PATH"):
            if _env(name):
                env[name] = _env(name)
        kwargs = {"timeout": 1, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "env": env}'''), (
    '''    if kwargs.get("platform") == "cli":
        _report_session("resume", **kwargs)''',
    '''    return  # FLEET-V023-PATCH: frozen client env names the creating tab; launcher reports resumes''')]


def worker(directory):
    os.umask(0o077)
    request = {}
    upgrade = None
    lock = None
    try:
        request = json.loads((directory / "request.json").read_text())
        if not isinstance(request, dict): raise Refuse("invalid worker request")
        args = argparse.Namespace(**request)
        upgrade = Upgrade(args)
        upgrade.run_dir = directory
        upgrade.policy()
        lock = (directory.parent / "lock").open("a")
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: raise Refuse("another upgrade is running")
        upgrade.preflight()  # Recheck under lock: queued jobs must not race upgrades.
        if (upgrade.before != request["before"] or str(upgrade.install) != request["install"]
                or str(upgrade.hh) != request["home"] or upgrade.target_sha != request["target_sha"]):
            raise Refuse("installation changed since submission")
        upgrade.status("running", "preflight passed")
        upgrade.execute()
        upgrade.status("complete", "%d tabs resumed" % len(upgrade.moved))
        return 0
    except Exception as exc:
        detail = str(exc) if isinstance(exc, Refuse) else "operation failed (" + type(exc).__name__ + ")"
        target = request.get("target", "unknown") if isinstance(request, dict) else "unknown"
        write_status(directory, target, upgrade.moved if upgrade is not None else [], "failed", detail)
        return 1
    finally:
        if lock is not None: lock.close()
        # Terminal status is durable before bootout can terminate this worker.
        if (directory / "job.plist").exists():
            try:
                label = "com.hermes.fleet-hermes-upgrade-" + directory.name
                call(["launchctl", "bootout", "gui/%d/%s" % (os.getuid(), label)], dict(os.environ))
            except Exception:
                log(directory, "launchd job cleanup failed")


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        return worker(Path(sys.argv[2]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", help="stable version/tag, e.g. v0.23.5")
    parser.add_argument("--dry-run", action="store_true", help="read-only plan; no downloads, locks or files")
    parser.add_argument("--tabs-only", action="store_true", help="resume tabs on an already installed target")
    parser.add_argument("--attended", action="store_true", help="acknowledge modules-attended marker")
    args = parser.parse_args()
    args.target = "v" + args.target.removeprefix("v")
    if not re.fullmatch(r"v(?:0|[1-9][0-9]{0,2})\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", args.target):
        parser.error("target must be a stable version/tag")
    try:
        upgrade = Upgrade(args).preflight()
        if args.dry_run: upgrade.plan()
        else: upgrade.submit()
        return 0
    except Exception as exc:
        detail = str(exc) if isinstance(exc, Refuse) else "preflight failed (" + type(exc).__name__ + ")"
        print("fleet-hermes-upgrade: " + detail, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
