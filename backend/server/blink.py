"""Optional Blink launcher for native Linux deployments."""
from __future__ import annotations

import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import uuid


logger = logging.getLogger(__name__)
DEFAULT_SLEEP_SECONDS = 60
MAX_SLEEP_SECONDS = 86400
SUPPORTED_LOADERS = frozenset({"vanilla", "fabric", "quilt", "forge", "neoforge"})
CGROUP_ROOT = Path("/sys/fs/cgroup")
_PANEL_GROUP = "panel"
_SERVER_GROUP_PREFIX = "blink-"
_delegated_root: Path | None = None
_setup_error: str | None = None
_port_lock = threading.Lock()
_reserved_ports: set[int] = set()

# Blink 2.x reports the child exit status on stderr while its listener stays up.
_JVM_EXIT = re.compile(
    r"\[\d{2}:\d{2}:\d{2}\] WARN\s+blink > Server process stopped with error code \((.{1,160})\)"
)
_JVM_ONLINE = re.compile(r"\[\d{2}:\d{2}:\d{2}\] INFO\s+blink::monitor > Server is now online")

# Enter the server's leaf before starting Blink, without preexec_fn in the
# threaded Flask process. exec retains Popen's PID and all three console pipes.
_ENTER_CGROUP = """\
import os
import sys
with open(sys.argv[1], 'w') as group:
    group.write(str(os.getpid()))
os.execv(sys.argv[2], sys.argv[2:])
"""


class BlinkError(ValueError):
    """Blink could not be configured or started."""


def executable() -> str | None:
    configured = os.environ.get("FABRICATOR_BLINK_EXECUTABLE", "")
    return shutil.which(configured) if os.path.isabs(configured) else None


def check_version(binary: str) -> None:
    result = subprocess.run(
        [binary, "--version"], capture_output=True, text=True, errors="replace", timeout=3, check=True
    )
    version = re.fullmatch(r"blink (\d+)\.(\d+)\.\d+(?:[-+]\S+)?", result.stdout.strip())
    if not version or int(version[1]) != 2 or int(version[2]) < 3:
        raise BlinkError("Automatic sleep requires Blink 2.3.0 or a later Blink 2.x release")


def initialize() -> None:
    """Prepare the delegated subtree before Fabricator can start any children."""
    global _delegated_root, _setup_error
    if not os.environ.get("FABRICATOR_BLINK_EXECUTABLE") or _delegated_root is not None:
        return
    binary = executable()
    if sys.platform != "linux" or binary is None:
        _setup_error = "Blink requires Linux and an executable FABRICATOR_BLINK_EXECUTABLE path"
        logger.warning("%s", _setup_error)
        return

    try:
        check_version(binary)
        membership = Path("/proc/self/cgroup").read_text()
        group = next((line[3:] for line in membership.splitlines() if line.startswith("0::")), "/")
        root = CGROUP_ROOT / group.lstrip("/")
        if root == CGROUP_ROOT or "memory" not in (root / "cgroup.controllers").read_text().split():
            raise BlinkError("the Fabricator service needs a delegated memory controller")
        panel = root / _PANEL_GROUP
        panel.mkdir(exist_ok=True)
        (panel / "cgroup.procs").write_text(str(os.getpid()))
        (root / "cgroup.subtree_control").write_text("+memory")
        _delegated_root = root
        _setup_error = None
    except (OSError, BlinkError, subprocess.SubprocessError) as exc:
        _setup_error = f"Could not initialize Blink: {exc}"
        logger.warning("%s", _setup_error)


def unavailable_reason() -> str | None:
    if _setup_error:
        return _setup_error
    if _delegated_root is None or executable() is None:
        return "Configure the native Linux Blink integration on this Fabricator installation"
    return None


def public_address(server: dict) -> str:
    host = ipaddress.ip_address(server.get("serverIp") or "0.0.0.0")
    port = int(server.get("port", 25565))
    if not 1 <= port <= 65535:
        raise BlinkError("Invalid public Blink port")
    return f"[{host}]:{port}" if host.version == 6 else f"{host}:{port}"


def backend_port(excluded: set[int], requested: int | None = None) -> int:
    """Check an explicit port or pick an unused loopback port for this run."""
    for _ in range(32):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("127.0.0.1", requested or 0))
                port = sock.getsockname()[1]
                if port not in excluded:
                    return port
        except OSError as exc:
            raise BlinkError(f"Could not bind the Blink backend port: {exc}") from exc
        if requested:
            raise BlinkError("The Blink backend port is already assigned")
    raise BlinkError("Could not allocate an unused Blink backend port")


def is_backend_port_reserved(port: int) -> bool:
    with _port_lock:
        return port in _reserved_ports


def config_text(server: dict, cwd: str, java_command: list[str], port: int) -> str:
    # TOML and JSON basic strings share the escapes emitted here.
    def quoted(value: str) -> str:
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")

    delay = int(server.get("blinkSleepSeconds", DEFAULT_SLEEP_SECONDS))
    if not 1 <= delay <= MAX_SLEEP_SECONDS:
        raise BlinkError(f"Blink sleep delay must be between 1 and {MAX_SLEEP_SECONDS} seconds")
    return f"""\
[public]
address = "{public_address(server)}"

[server]
address = "127.0.0.1:{port}"
directory = {quoted(str(Path(cwd).resolve()))}
command = {quoted(shlex.join(java_command))}
freeze_process = true
wake_on_start = true
save_before_freeze = true
wake_whitelist = true

[time]
sleep_after = {delay}
min_online_time = 0
deep_sleep_after = 0

[motd]
sleeping = {quoted(server.get("motd") or "Minecraft server")}

[advanced]
rewrite_server_properties = true
usage_stats = false

[config]
version = "2.3.0"
"""


def check_server_properties(directory: Path) -> None:
    """Check that Blink can read and rewrite the game listener's settings."""
    path = directory / "server.properties"
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise BlinkError(f"Expected a regular server.properties file in {directory}")
        with path.open("r+", encoding="utf-8") as properties:
            properties.read()
    except FileNotFoundError:
        if path.is_symlink() or not os.access(directory, os.W_OK | os.X_OK):
            raise BlinkError(f"Blink cannot create server.properties in {directory}") from None
    except (OSError, UnicodeError) as exc:
        raise BlinkError(f"Blink needs a writable UTF-8 server.properties file: {exc}") from exc


class BlinkRun:
    def __init__(self, server: dict, cwd: str, java_command: list[str], excluded_ports: set[int]):
        root = _delegated_root
        binary = executable()
        if root is None or binary is None:
            raise BlinkError(unavailable_reason() or "Blink executable is unavailable")
        server_id = str(server["id"])
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", server_id):
            raise BlinkError("Invalid server ID for a Blink cgroup")
        # Blink 2.3 logs failures to rewrite the file and keeps launching. A
        # stale public bind here would leave the proxy without a usable JVM.
        check_server_properties(Path(cwd))
        # A previous process can exit just before its watcher removes its
        # cgroup. Give each run its own leaf so that cleanup cannot signal or
        # remove a replacement instance that has already started.
        self.group = root / f"{_SERVER_GROUP_PREFIX}{server_id}-{uuid.uuid4().hex}"
        self.group.mkdir()
        try:
            if not all(os.access(self.group / name, os.W_OK) for name in
                       ("cgroup.procs", "cgroup.kill", "memory.reclaim")):
                raise BlinkError("The Blink cgroup needs writable process, kill and reclaim controls")
            self.config = tempfile.TemporaryDirectory(prefix="fabricator-blink-")
            path = Path(self.config.name) / "blink.toml"
            with _port_lock:
                port = backend_port(excluded_ports | _reserved_ports, server.get("blinkBackendPort"))
                path.write_text(config_text(server, cwd, java_command, port), encoding="utf-8")
                _reserved_ports.add(port)
        except (OSError, ValueError):
            self.group.rmdir()
            raise
        self.command = [
            sys.executable, "-c", _ENTER_CGROUP, str(self.group / "cgroup.procs"),
            binary, "--config", str(path), "start",
        ]
        self.port = port
        self.jvm_exit_error: str | None = None

    def observe_stderr(self, line: str) -> None:
        line = line.rstrip("\r\n")
        exit_match = _JVM_EXIT.fullmatch(line)
        if exit_match:
            self.jvm_exit_error = exit_match[1]
        elif self.jvm_exit_error and _JVM_ONLINE.fullmatch(line):
            self.jvm_exit_error = None

    def populated(self) -> bool:
        return "populated 1" in (self.group / "cgroup.events").read_text().splitlines()

    def pids(self) -> list[int]:
        return [int(pid) for pid in (self.group / "cgroup.procs").read_text().split()]

    def kill(self) -> bool:
        if not self.populated():
            return False
        (self.group / "cgroup.kill").write_text("1")
        return True

    def close(self) -> None:
        self.group.rmdir()
        with _port_lock:
            _reserved_ports.discard(self.port)
        self.config.cleanup()
