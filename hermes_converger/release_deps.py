"""Release-owned chief-spec pin and host-derived node service environment."""
from __future__ import annotations

import json
import os
import pathlib
import plistlib
import pwd
import re
import subprocess
import sys
import time

from . import core
from .unit_env import atomic_write, read_regular

SHA = re.compile(r"[0-9a-f]{40}")
ENV_KEYS = {"HERMES_INSTALL_ROOT", "HERMES_UNIT_PATHS"}
DROP_IN = pathlib.Path("/etc/systemd/system/chief-node.service.d/90-hermes-release.conf")


def hold(reason: str):
    raise core.Deferred("node_release:" + reason)


def requirements(git, target):
    # Read immutable Git objects, never the editable live checkout. Check modes
    # and blob size before show so a symlink or oversized blob cannot be policy.
    try:
        directory = git("ls-tree", target, "--", "release", spec=False).stdout
        if not directory:
            return None
        if directory.startswith("120000 "):
            hold("manifest_symlink")
        entry = git("ls-tree", target, "--", "release/requires.json", spec=False).stdout
        if not entry:
            return None
        mode, kind, _ = entry.split(None, 2)
        if mode == "120000":
            hold("manifest_symlink")
        if mode not in {"100644", "100755"} or kind != "blob":
            hold("manifest_unreadable_or_invalid")
        obj = target + ":release/requires.json"
        if int(git("cat-file", "-s", obj, spec=False).stdout) > 8192:
            hold("manifest_unreadable_or_invalid")
        content = git("show", obj, spec=False).stdout
        return parse_requirements(content)
    except core.Deferred:
        raise
    except Exception:
        hold("manifest_unreadable_or_invalid")


def parse_requirements(content):
    try:
        data = json.loads(content)
    except ValueError:
        hold("manifest_unreadable_or_invalid")
    if (not isinstance(data, dict) or set(data) != {"chief_spec", "env_required"}
            or not isinstance(data["chief_spec"], str)
            or not SHA.fullmatch(data["chief_spec"]) or data["chief_spec"] == "0" * 40
            or not isinstance(data["env_required"], list)
            or any(not isinstance(key, str) or key not in ENV_KEYS for key in data["env_required"])
            or len(set(data["env_required"])) != len(data["env_required"])):
        hold("manifest_invalid_schema")
    return data


def valid_env(key: str, value) -> bool:
    if not isinstance(value, str) or not value or any(c in value for c in "\n\r\0"):
        return False
    if key == "HERMES_INSTALL_ROOT":
        return pathlib.Path(value).is_absolute() and pathlib.Path(value).is_dir()
    try:
        paths = json.loads(value)
        return (isinstance(paths, list) and 0 < len(paths) <= 64
                and all(isinstance(p, str) and pathlib.Path(p).is_absolute()
                        and pathlib.Path(p).is_file() for p in paths))
    except (ValueError, OSError):
        return False


def systemctl(*args):
    return subprocess.run([core._resolve_tool("systemctl"), *args],
                          capture_output=True, text=True, timeout=30, check=True)


def unit_properties(unit: str) -> dict:
    result = systemctl("show", unit, "--property=LoadState,Environment,EnvironmentFiles,"
                       "UnsetEnvironment,WorkingDirectory,FragmentPath,DropInPaths")
    props = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if props.get("LoadState") != "loaded":
        hold("unit_unavailable:" + unit)
    return props


def systemd_words(value: str) -> list:
    """Decode systemctl's strv rendering, not shell syntax.

    Bare entries are literal (including embedded JSON quotes); whole quoted
    entries use systemd C escapes and shell_maybe_quote's escaped $ and `.
    """
    words = []
    whitespace = " \t\r\n"
    escapes = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r",
               "t": "\t", "v": "\v", "s": " ", "\\": "\\", '"': '"',
               "'": "'", "$": "$", "`": "`"}
    i = 0
    while i < len(value):
        if value[i] in whitespace:
            i += 1
            continue
        if value[i] != '"':
            end = i
            while end < len(value) and value[end] not in whitespace:
                end += 1
            words.append(value[i:end])
            i = end
            continue
        i += 1
        word = bytearray()
        while i < len(value) and value[i] != '"':
            char = value[i]
            i += 1
            if char == "\\":
                if i == len(value):
                    raise ValueError("trailing_escape")
                char = value[i]
                i += 1
                if char in escapes:
                    char = escapes[char]
                else:
                    width = {"x": 2, "u": 4, "U": 8}.get(char, 3 if char in "01234567" else 0)
                    if not width:
                        raise ValueError("unknown_escape")
                    base = 8 if char in "01234567" else 16
                    if base == 8:
                        i -= 1
                    digits = value[i:i + width]
                    if len(digits) != width or not re.fullmatch(r"[0-7]+" if base == 8 else r"[0-9a-fA-F]+", digits):
                        raise ValueError("invalid_escape")
                    i += width
                    code = int(digits, base)
                    if code == 0 or code > 0x10ffff:
                        raise ValueError("invalid_codepoint")
                    if base == 8 or char == "x":
                        word.append(code)
                        continue
                    char = chr(code)
            word.extend(char.encode("utf-8"))
        if i == len(value) or (i + 1 < len(value) and value[i + 1] not in whitespace):
            raise ValueError("invalid_quotes")
        words.append(word.decode("utf-8"))
        i += 1
    return words


def environment(props: dict) -> dict:
    try:
        return dict(item.split("=", 1) for item in systemd_words(props.get("Environment", "")))
    except ValueError:
        hold("unit_environment_unparseable")


def check_overrides(props: dict, required: list) -> None:
    # EnvironmentFile overrides Environment= even when our drop-in sorts last.
    # Accept simple files with unrelated keys; never echo their contents.
    for item in systemd_words(props.get("UnsetEnvironment", "")):
        if item.split("=", 1)[0] in required:
            hold("unit_unsets_required_env:" + item.split("=", 1)[0])
    files = props.get("EnvironmentFiles", "")
    pattern = r"(\S+) \(ignore_errors=(yes|no)\)"
    if re.sub(pattern, "", files).strip():
        hold("unit_environment_files_ambiguous")
    for name, optional in re.findall(pattern, files):
        if not name.startswith("/") or any(c in name for c in "%*?[]\\"):
            hold("unit_environment_files_ambiguous")
        try:
            content = read_regular(pathlib.Path(name)).decode()
        except FileNotFoundError:
            if optional == "yes":
                continue
            hold("unit_environment_file_missing")
        for line in content.splitlines():
            line = line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            key, sep, value = line.partition("=")
            if not sep or not re.fullmatch(r"[A-Z_][A-Z_0-9]*", key) or value.endswith("\\"):
                hold("unit_environment_file_ambiguous")
            if key in required:
                hold("unit_environment_file_overrides:" + key)


class ServiceEnvironment:
    def __init__(self, ops, required):
        self.ops, self.required = ops, required
        self.changed = False
        self.reload_needed = False
        self.old = None
        self.values = {}
        self.path = DROP_IN

    def inspect(self):
        if not self.required:
            return
        if core.IS_MACOS:
            account = pwd.getpwnam(os.environ.get("CHIEF_RUNTIME_USER", "root"))
            if not account.pw_uid:
                hold("macos_login_user_required")
            home = pathlib.Path(account.pw_dir)
            self.path = home / "Library/LaunchAgents/com.chief.node.plist"
            data = plistlib.loads(read_regular(self.path))
            if data.get("Label") != "com.chief.node":
                hold("wrong_node_plist_label")
            current = data.get("EnvironmentVariables", {})
            if not isinstance(current, dict):
                hold("node_plist_environment_invalid")
            target = core._launchd_target("chief-node", "com.chief.node")
            probe = subprocess.run([core._resolve_tool("launchctl"), "print", target.rsplit("/", 1)[0]],
                                   capture_output=True, timeout=10)
            if probe.returncode:
                hold("gui_unavailable")
        else:
            props = unit_properties("chief-node.service")
            check_overrides(props, self.required)
            current = environment(props)
        missing = []
        for key in self.required:
            if key in current:
                if not valid_env(key, current[key]):
                    hold("invalid_service_env:" + key)
            else:
                missing.append(key)
        if not missing:
            return
        if core.IS_MACOS:
            gateways = []
            for path in sorted((home / "Library/LaunchAgents").glob("*gateway*.plist")):
                data = plistlib.loads(read_regular(path))
                label = data.get("Label", "")
                if "hermes" in label and "gateway" in label:
                    gateways.append(path)
            if len(gateways) != 1:
                hold("gateway_plist_missing_or_ambiguous")
            derived = {"HERMES_INSTALL_ROOT": str(home / ".hermes/hermes-agent"),
                       "HERMES_UNIT_PATHS": json.dumps([str(gateways[0])])}
        else:
            gateway = unit_properties("hermes-gateway.service")
            root = gateway.get("WorkingDirectory", "")
            # A generic working directory is not an install inventory.
            if not (pathlib.Path(root) / "hermes_cli").is_dir():
                hold("gateway_install_root_ambiguous")
            paths = [gateway.get("FragmentPath", ""), *systemd_words(gateway.get("DropInPaths", ""))]
            derived = {"HERMES_INSTALL_ROOT": root, "HERMES_UNIT_PATHS": json.dumps(paths)}
        # Never combine one administrator-provided inventory with another
        # installation's inferred paths.
        for key in self.required:
            if key in current:
                actual = json.loads(current[key]) if key == "HERMES_UNIT_PATHS" else current[key]
                expected = json.loads(derived[key]) if key == "HERMES_UNIT_PATHS" else derived[key]
                if actual != expected:
                    hold("service_env_conflicts_gateway:" + key)
        self.values = {key: derived[key] for key in missing}
        for key, value in self.values.items():
            if not valid_env(key, value):
                hold("cannot_derive_service_env:" + key)
        if core.IS_MACOS:
            self.old = {key: current.get(key) for key in self.values}
        else:
            # Only create our own file; never replace an administrator's file.
            if self.path.exists() or self.path.is_symlink():
                hold("managed_drop_in_conflicts")
            core.trusted_path(self.path.parent if self.path.parent.exists() else self.path.parent.parent)

    def patch_mac(self, values):
        self.ops.run_artifact([sys.executable, "-I", str(pathlib.Path(__file__).with_name("unit_env.py")),
                               str(self.path)], self.ops.artifact_path("hermes-node"),
                              input=json.dumps(values), capture_output=True, text=True, check=True)

    def apply(self):
        if not self.values:
            return
        core.guard_mutation()
        self.ops.journal_before("node_service_env", {"keys": sorted(self.values)})
        if core.IS_MACOS:
            self.changed = self.reload_needed = True
            self.patch_mac(self.values)
        else:
            parent = self.path.parent
            core.trusted_path(parent if parent.exists() else parent.parent)
            parent.mkdir(exist_ok=True)
            core.trusted_path(parent)
            # systemd double-quoted assignments: escape backslashes, quotes and %.
            lines = ["[Service]"]
            for key, value in sorted(self.values.items()):
                value = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
                lines.append('Environment="' + key + "=" + value + '"')
            self.changed = True
            atomic_write(self.path, ("\n".join(lines) + "\n").encode())
            systemctl("daemon-reload")
            props = unit_properties("chief-node.service")
            check_overrides(props, self.required)
            actual = environment(props)
            if (any(actual.get(k) != v for k, v in self.values.items())
                    or any(not valid_env(k, actual.get(k)) for k in self.required)):
                hold("service_env_not_effective")

    def restore(self):
        if not self.changed:
            return
        core.guard_mutation()
        if core.IS_MACOS:
            self.patch_mac(self.old)
            self.reload_needed = True
        else:
            core.trusted_path(self.path.parent)
            self.path.unlink(missing_ok=True)
            systemctl("daemon-reload")
        self.changed = False

    def reload_launchd(self):
        if not core.IS_MACOS or not self.reload_needed:
            return
        core.guard_mutation()
        target = core._launchd_target("chief-node", "com.chief.node")
        launchctl = core._resolve_tool("launchctl")
        # kickstart alone retains the previously loaded EnvironmentVariables.
        cwd = self.ops.artifact_path("hermes-node")
        def run(*args, timeout=5):
            return self.ops.run_artifact([launchctl, *args], cwd, capture_output=True,
                                         check=False, timeout=timeout)

        def bootstrap():
            for delay in (0, 0.25, 0.5, 1):
                if delay:
                    time.sleep(delay)
                result = run("bootstrap", target.rsplit("/", 1)[0], str(self.path))
                if result.returncode == 0:
                    return
                if result.returncode not in {5, 37}:
                    break
            raise core.ConvergerError("node_release:launchd_bootstrap_failed")

        try:
            result = run("bootout", target)
            if result.returncode not in {0, 3, 113}:
                raise core.ConvergerError("node_release:launchd_bootout_failed")
            deadline = time.monotonic() + 10
            while True:
                # bootout returns before teardown finishes. Only a missing job
                # (ESRCH / launchctl's service-not-found status) permits bootstrap.
                result = run("print", target, timeout=1)
                if result.returncode in {3, 113}:
                    break
                if result.returncode or time.monotonic() >= deadline:
                    raise core.ConvergerError("node_release:launchd_unload_failed")
                time.sleep(0.25)
            bootstrap()
        except Exception:
            # Recovery also runs when already rolling back. Bootstrap is safe
            # only after the previous plist was successfully restored.
            try:
                self.patch_mac(self.old)
            except Exception:
                job_state = "unknown"
                try:
                    result = run("print", target, timeout=1)
                    if result.returncode == 0:
                        job_state = "loaded"
                    elif result.returncode in {3, 113}:
                        job_state = "unloaded"
                except Exception:
                    pass
                raise core.Deferred("node_release:plist_restore_failed",
                                    {"launchd_job_state": job_state}) from None
            self.changed = False
            try:
                bootstrap()
            except Exception:
                raise core.ConvergerError("node_release:launchd_recovery_failed") from None
            self.reload_needed = False
            raise core.ConvergerError("node_release:launchd_reload_failed") from None
        self.reload_needed = False


class NodeRelease:
    def __init__(self, ops, previous_node):
        self.ops = ops
        self.previous_node = previous_node
        self.previous_spec = None
        self.previous_spec_branch = None
        self.node_changed = False
        self.spec_changed = False
        self.service = None
        self.active = False
        self.rollback_attempted = False
        self.install_started = False

    def git(self, *args, spec=True, check=True):
        path = (str(pathlib.Path(self.ops._chief_code_root()) / "chief-spec") if spec
                else self.ops.artifact_path("hermes-node"))
        return self.ops.run_artifact([core._resolve_tool("git"), *args], path,
                                     env=core._git_fetch_env(), capture_output=True,
                                     text=True, timeout=120, check=check)

    def prepare(self, target):
        data = requirements(self.git, target)
        if data is None:
            return
        self.active = True
        if not isinstance(self.previous_node, str) or not SHA.fullmatch(self.previous_node):
            hold("previous_node_ref_unavailable")
        try:
            if core.IS_MACOS and pwd.getpwnam(os.environ.get("CHIEF_RUNTIME_USER", "root")).pw_uid == 0:
                hold("macos_login_user_required")
            self.service = ServiceEnvironment(self.ops, data["env_required"])
            self.service.inspect()
            if self.git("status", "--porcelain", "--untracked-files=all").stdout.strip():
                hold("chief_spec_dirty")
            self.previous_spec = self.git("rev-parse", "--verify", "HEAD").stdout.strip()
            if not SHA.fullmatch(self.previous_spec):
                hold("previous_spec_ref_unavailable")
            branch = self.git("symbolic-ref", "-q", "HEAD", check=False)
            if branch.returncode not in {0, 1}:
                hold("previous_spec_branch_unavailable")
            if branch.returncode == 0:
                self.previous_spec_branch = branch.stdout.strip()
                if not self.previous_spec_branch.startswith("refs/heads/"):
                    hold("previous_spec_branch_unavailable")
            if self.git("fetch", "origin", "+refs/heads/main:refs/remotes/origin/main", check=False).returncode:
                hold("chief_spec_fetch_failed")
            target = data["chief_spec"]
            resolved = self.git("rev-parse", "--verify", target + "^{commit}", check=False)
            if resolved.returncode or resolved.stdout.strip() != target:
                hold("chief_spec_not_commit")
            # The release pin must be reachable from the freshly fetched main.
            # Older pins remain legal for an intentional node release rollback.
            if self.git("merge-base", "--is-ancestor", target, "refs/remotes/origin/main", check=False).returncode:
                hold("chief_spec_not_on_origin_main")
            self.ops.journal_before("node_release_snapshot", {"node_ref": self.previous_node,
                                                              "chief_spec_ref": self.previous_spec,
                                                              "chief_spec_branch": self.previous_spec_branch})
            self.target_spec = target
        except core.Deferred:
            raise
        except Exception:
            # Never expose git credentials, unit environments or build output.
            hold("dependency_or_service_preflight_failed")

    def apply(self):
        # All inspect/spec/env preflight has completed before either checkout.
        try:
            self.spec_changed = True
            self.git("checkout", "--detach", self.target_spec)
            self.service.apply()
        except core.Deferred:
            raise
        except Exception:
            hold("dependency_or_service_apply_failed")

    def restore_files(self):
        errors = []
        if self.service:
            try:
                self.service.restore()
            except Exception as exc:
                errors.append(exc)
        if self.spec_changed:
            try:
                if self.previous_spec_branch:
                    branch = self.git("rev-parse", "--verify", self.previous_spec_branch, check=False)
                    if branch.returncode or branch.stdout.strip() != self.previous_spec:
                        hold("chief_spec_branch_changed_during_release")
                    self.git("checkout", "--no-guess", self.previous_spec_branch[len("refs/heads/"):], "--")
                else:
                    self.git("checkout", "--detach", self.previous_spec)
                self.spec_changed = False
            except Exception as exc:
                errors.append(exc)
        if self.node_changed and self.previous_node and SHA.fullmatch(self.previous_node):
            try:
                self.git("checkout", "--detach", self.previous_node, spec=False)
                self.node_changed = False
            except Exception as exc:
                errors.append(exc)
        if errors:
            if all(isinstance(exc, core.Deferred) for exc in errors):
                raise errors[0]
            raise core.ConvergerError("node_release:restore_files_failed") from errors[0]
