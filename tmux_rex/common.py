"""Shared paths, durable single-writer state, and bounded local RPC."""

import fcntl
import json
import os
import socket
import stat
import sys
import tempfile
import uuid
from pathlib import Path


def token():
    return uuid.uuid4().hex


def state_dir():
    if os.environ.get("TRB_STATE_DIR"):
        return Path(os.environ["TRB_STATE_DIR"])
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "tmux-rex-bridge"


def runtime_dir():
    if os.environ.get("TRB_RUNTIME_DIR"):
        return Path(os.environ["TRB_RUNTIME_DIR"])
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base:
        return Path(base) / "tmux-rex-bridge"
    return Path("/tmp") / f"tmux-rex-bridge-{os.getuid()}"


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError(f"Expected a private directory owned by this user at {path}")


def socket_path():
    return str(runtime_dir() / "daemon.sock")


def executable():
    return os.environ.get("TRB_EXECUTABLE") or str(Path(sys.argv[0]).resolve())


def tmux_env():
    env = os.environ.copy()
    for var in tuple(env):
        if var in ("TMUX", "TMUX_PANE") or var.startswith(("REX_", "TRB_")):
            del env[var]
    # The daemon and Rex server do not necessarily inherit Home Manager's
    # login-shell variables. Follow its socket policy when packaged for HM.
    # A standalone invocation inherits the same defaults as normal tmux.
    if os.environ.get("TRB_SECURE_SOCKET") == "true":
        env.setdefault("TMUX_TMPDIR", env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    return env


def tmux_command(*args):
    binary = os.environ.get("TRB_TMUX", "tmux")
    path = os.environ.get("TRB_TMUX_SOCKET")
    return [binary, *(["-S", path] if path else []), *args]


def rex_command(*args):
    return [os.environ.get("TRB_REX", "rex"), "--autostart=false", "--timeout=5s", *args]


def encode(message):
    return (json.dumps(message, separators=(",", ":")) + "\n").encode()


def connect(message, timeout=10):
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.settimeout(timeout)
        sock.connect(socket_path())
        sock.sendall(encode(message))
        return sock
    except BaseException:
        sock.close()
        raise


def take_lock(directory, filename="lock"):
    private_directory(directory)
    lock = (directory / filename).open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        lock.close()
        raise RuntimeError("Another bridge is running") from error
    return lock


class Registry:
    """One daemon owns the registry. Save intent before remote mutations."""

    def __init__(self):
        directory = state_dir()
        self.lock = take_lock(directory)
        self.path = directory / "registry.json"
        try:
            if not self.path.exists():
                self.data = {"version": 2, "owner": token(), "links": {}}
                self.save()
                return
            self.saved = self.path.read_bytes()
            self.data = json.loads(self.saved)
            if (
                not isinstance(self.data, dict)
                or self.data.get("version") != 2
                or not isinstance(self.data.get("owner"), str)
                or not isinstance(self.data.get("links"), dict)
                or not all(isinstance(v, dict) for v in self.data["links"].values())
            ):
                raise RuntimeError(f"Unsupported registry at {self.path}")
            blocks = [v["block"] for v in self.data["links"].values() if v.get("block")]
            if len(blocks) != len(set(blocks)):
                raise RuntimeError(f"Conflicting block assignments at {self.path}")
        except BaseException:
            self.close()
            raise

    def save_if_changed(self):
        if self.saved != encode(self.data):
            self.save()

    def save(self):
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as fp:
            try:
                value = encode(self.data)
                fp.write(value)
                fp.flush()
                os.fsync(fp.fileno())
                os.replace(fp.name, self.path)
                self.saved = value
            finally:
                Path(fp.name).unlink(missing_ok=True)
        fd = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def close(self):
        self.lock.close()
