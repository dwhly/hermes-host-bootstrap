"""Bounded service-file IO; the plist writer runs as the configured login user."""
from __future__ import annotations

import json
import os
import pathlib
import plistlib
import stat
import sys
import tempfile


def read_regular(path: pathlib.Path, limit: int = 65536) -> bytes:
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not_regular")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("oversize")
        return data
    finally:
        os.close(fd)


def atomic_write(path: pathlib.Path, data: bytes, mode: int = 0o644) -> None:
    fd, name = tempfile.mkstemp(prefix=".node-release-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(name, str(path))
    finally:
        if os.path.exists(name):
            os.unlink(name)


def patch_plist(path: pathlib.Path, values: dict) -> None:
    data = plistlib.loads(read_regular(path))
    if data.get("Label") != "com.chief.node":
        raise ValueError("wrong_node_label")
    env = data.setdefault("EnvironmentVariables", {})
    for key, value in values.items():
        if key not in {"HERMES_INSTALL_ROOT", "HERMES_UNIT_PATHS"}:
            raise ValueError("unsupported_env")
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    atomic_write(path, plistlib.dumps(data), stat.S_IMODE(path.stat().st_mode))


if __name__ == "__main__":
    # Called through HostOps.run_artifact, which drops groups/gid/uid first.
    # No plist contents or subprocess diagnostics (possibly secrets) are printed.
    try:
        patch_plist(pathlib.Path(sys.argv[1]), json.loads(sys.stdin.read(8192)))
    except Exception:
        sys.exit(1)
