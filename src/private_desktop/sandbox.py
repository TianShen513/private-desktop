"""Docker lifecycle with an enforced, offline execution boundary."""

from __future__ import annotations

import importlib.resources
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import time
import uuid

from .process import capture, ProcessError

IMAGE = "private-desktop:0.1.0"
APP = "privacy-demo"
LABEL = "io.github.private-desktop.owner"
# One desktop per agent. Each is a separate container with the same limits.
MAX_AGENTS = 8
MEMORY_BYTES = 1024**3
# Exit codes set by entrypoint.sh, mapped to stable diagnostics.
STARTUP_EXITS = {
    21: "desktop_display_failed",
    22: "desktop_window_manager_failed",
    23: "desktop_accessibility_failed",
    24: "desktop_process_exited",
}
TMPFS = {
    "/tmp": "rw,nosuid,nodev,noexec,size=256m,mode=1777",
    "/run": "rw,nosuid,nodev,noexec,size=64m,uid=1000,gid=1000,mode=700",
    "/home/desktop": "rw,nosuid,nodev,noexec,size=128m,uid=1000,gid=1000,mode=700",
}
ASSETS = ("Dockerfile", "entrypoint.sh", "demo.py", "checksums.txt", "AGENT_DESKTOP_LICENSE")
# Go template field names from `docker info`: OS type, then cgroup support for each limit we set.
ENGINE_INFO = "{{.OSType}} {{.MemoryLimit}} {{.PidsLimit}} {{.CPUCfsQuota}}"


class SandboxError(Exception):
    """A stable diagnostic code, never raw backend text."""


def state_directory() -> Path:
    override = os.environ.get("PRIVATE_DESKTOP_HOME")
    path = Path(override).expanduser() if override else Path.home() / ".private-desktop"
    if not path.is_absolute() or path.is_symlink():
        raise SandboxError("unsafe_state_directory")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        info = path.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise SandboxError("unsafe_state_directory")
    return path


def owner_id(directory: Path) -> str:
    path = directory / "owner"
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        if path.is_symlink() or path.stat().st_size > 64:
            raise SandboxError("unsafe_owner_file")
        value = path.read_text(encoding="ascii").strip()
    else:
        value = uuid.uuid4().hex
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(value + "\n")
    if not re.fullmatch(r"[0-9a-f]{32}", value):
        raise SandboxError("unsafe_owner_file")
    return value


def check_socket(path: str) -> None:
    """Distinguish a stopped daemon from a socket this user may not open (common on Linux)."""
    try:
        info = os.stat(path)
    except PermissionError:
        raise SandboxError("docker_permission_denied") from None
    except OSError:
        raise SandboxError("docker_not_running") from None
    if not stat.S_ISSOCK(info.st_mode):
        raise SandboxError("docker_not_running")
    if not os.access(path, os.R_OK | os.W_OK):
        raise SandboxError("docker_permission_denied")


def build_context() -> bytes:
    """The image recipe as an in-memory tar, so the engine never needs to read host paths."""
    assets = importlib.resources.files("private_desktop").joinpath("assets")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name in ASSETS:
            data = assets.joinpath(name).read_bytes()
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            entry.mode = 0o644
            archive.addfile(entry, io.BytesIO(data))
    return buffer.getvalue()


class Sandbox:
    app = APP

    def __init__(self, directory: Path | None = None, index: int = 1):
        if type(index) is not int or not 1 <= index <= MAX_AGENTS:
            raise SandboxError("invalid_agent_count")
        self.directory = directory if directory is not None else state_directory()
        self.owner = owner_id(self.directory)
        self.index = index
        # The first desktop keeps the original name; others add their number.
        self.name = "private-desktop-" + self.owner[:12] + ("" if index == 1 else f"-{index}")
        self.docker = shutil.which("docker")

    def docker_capture(self, args: list[str], *, timeout: float = 20) -> bytes:
        if self.docker is None:
            raise SandboxError("docker_not_installed")
        try:
            return capture([self.docker, *args], timeout=timeout)
        except ProcessError as exc:
            raise SandboxError(str(exc)) from None

    def is_podman(self) -> bool:
        try:
            return b"podman" in self.docker_capture(["--version"]).lower()
        except SandboxError:
            return False

    def check_engine(self) -> None:
        # Docker's context setting takes precedence over DOCKER_HOST.
        endpoint = None if os.environ.get("DOCKER_CONTEXT") else os.environ.get("DOCKER_HOST")
        if not endpoint:
            try:
                endpoint = self.docker_capture([
                    "context", "inspect", "--format", "{{.Endpoints.docker.Host}}",
                ]).decode("utf-8").strip()
            except SandboxError:
                # podman-docker provides a `docker` command without contexts.
                if self.is_podman():
                    raise SandboxError("podman_not_supported") from None
                raise
        if not endpoint.startswith(("unix://", "npipe://")):
            raise SandboxError("remote_docker_not_allowed")
        if endpoint.startswith("unix://") and os.name != "nt":
            check_socket(endpoint[len("unix://"):])
        fields = self.docker_capture(["info", "--format", ENGINE_INFO], timeout=15).split()
        if not fields or fields[0] != b"linux":
            raise SandboxError("linux_containers_required")
        # Rootless Linux engines may lack delegated cgroup controllers; never run unlimited.
        if fields[1:] != [b"true"] * 3:
            raise SandboxError("resource_limits_unavailable")

    def check_capacity(self, count: int) -> None:
        """Refuse a set of desktops whose memory limits exceed what the engine has."""
        try:
            total = int(self.docker_capture(["info", "--format", "{{.MemTotal}}"], timeout=15))
        except ValueError:
            raise SandboxError("process_failed") from None
        if total < count * MEMORY_BYTES:
            raise SandboxError("insufficient_engine_memory")

    def owned_names(self) -> set[str]:
        """Names of every container, running or not, that carries this launcher's label."""
        output = self.docker_capture([
            "ps", "--all", "--filter", f"label={LABEL}={self.owner}", "--format", "{{.Names}}",
        ])
        return set(output.decode("utf-8", "replace").split())

    def inspect(self) -> dict:
        try:
            items = json.loads(self.docker_capture(["inspect", self.name]))
        except (ValueError, UnicodeError, SandboxError):
            raise SandboxError("sandbox_not_running") from None
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            raise SandboxError("invalid_sandbox")
        return items[0]

    def startup_failure(self, item: dict) -> str | None:
        """Why this launcher's container stopped, or None while it is running.

        A desktop that exits while starting is a different fault from a container
        with unsafe settings, and is reported from its exit status alone.
        """
        state = item.get("State") or {}
        labels = (item.get("Config") or {}).get("Labels") or {}
        if state.get("Running") is True or labels.get(LABEL) != self.owner:
            return None
        if state.get("OOMKilled") is True:
            return "desktop_out_of_memory"
        return STARTUP_EXITS.get(state.get("ExitCode"), "desktop_exited_during_startup")

    def verify(self, item: dict | None = None) -> dict:
        item = self.inspect() if item is None else item
        config = item.get("Config") or {}
        host = item.get("HostConfig") or {}
        labels = config.get("Labels") or {}
        if labels.get(LABEL) != self.owner:
            raise SandboxError("unowned_container")
        checks = (
            item.get("State", {}).get("Running") is True,
            config.get("User") == "1000:1000",
            host.get("NetworkMode") == "none",
            host.get("ReadonlyRootfs") is True,
            host.get("Privileged") is False,
            "ALL" in (host.get("CapDrop") or []),
            not host.get("CapAdd"),
            any(option in ("no-new-privileges", "no-new-privileges:true")
                for option in (host.get("SecurityOpt") or [])),
            all(option in ("no-new-privileges", "no-new-privileges:true")
                for option in (host.get("SecurityOpt") or [])),
            not host.get("Binds"),
            not host.get("Devices"),
            not host.get("DeviceRequests"),
            not host.get("PortBindings"),
            host.get("PidMode", "") == "",
            host.get("IpcMode", "") in ("private", ""),
            host.get("UTSMode", "") == "",
            host.get("Memory", 0) > 0,
            0 < host.get("PidsLimit", 0) <= 512,
            host.get("NanoCpus", 0) > 0,
            host.get("Tmpfs") == TMPFS,
            set(item.get("NetworkSettings", {}).get("Networks", {"none": {}})) == {"none"},
            all(mount.get("Type") == "tmpfs" and mount.get("Destination") in TMPFS
                for mount in item.get("Mounts", [])),
            host.get("LogConfig", {}).get("Type") == "none",
        )
        if not all(checks):
            raise SandboxError("unsafe_container_configuration")
        return item

    def start_arguments(self) -> list[str]:
        args = [
            "run", "--detach", "--name", self.name, "--label", f"{LABEL}={self.owner}",
            "--pull", "never", "--network", "none", "--read-only", "--user", "1000:1000",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
            "--pids-limit", "256", "--memory", str(MEMORY_BYTES), "--cpus", "2", "--shm-size", "64m",
            # Linux daemons can default to shareable IPC; request private explicitly.
            "--ipc", "private",
            "--log-driver", "none", "--restart", "no",
        ]
        for destination, options in TMPFS.items():
            args.extend(["--tmpfs", destination + ":" + options])
        return [*args, IMAGE]

    def start(self) -> dict:
        self.check_engine()
        try:
            existing = self.inspect()
        except SandboxError as exc:
            if str(exc) != "sandbox_not_running":
                raise
        else:
            if (existing.get("Config", {}).get("Labels") or {}).get(LABEL) != self.owner:
                raise SandboxError("unowned_container")
            if existing.get("State", {}).get("Running"):
                self.verify(existing)
                return self.status()
            self.docker_capture(["rm", self.name])
        try:
            self.docker_capture(self.start_arguments())
        except SandboxError:
            raise SandboxError("start_failed_build_image_first") from None
        try:
            for _ in range(30):
                item = self.inspect()
                failure = self.startup_failure(item)
                if failure:
                    raise SandboxError(failure)
                self.verify(item)
                try:
                    self.docker_capture(["exec", self.name, "test", "-f", "/run/private-desktop/ready"])
                    return self.status()
                except SandboxError:
                    time.sleep(0.5)
            raise SandboxError("desktop_start_timeout")
        except BaseException:
            self.stop()
            raise

    def status(self) -> dict:
        self.check_engine()
        self.verify()
        return {"running": True, "network": "none", "shared_folders": False,
                "image": IMAGE, "app": self.app, "persistent_desktop_data": False}

    def stop(self) -> dict:
        self.check_engine()
        try:
            item = self.inspect()
        except SandboxError:
            return {"running": False}
        if (item.get("Config", {}).get("Labels") or {}).get(LABEL) != self.owner:
            raise SandboxError("unowned_container")
        self.docker_capture(["rm", "--force", self.name])
        return {"running": False, "desktop_state_removed": True}

    def stop_all(self) -> dict:
        """Remove every desktop this launcher owns, however many were started."""
        self.check_engine()
        names = self.owned_names()
        removed = 0
        for index in range(1, MAX_AGENTS + 1):
            sandbox = self if index == self.index else Sandbox(self.directory, index)
            if sandbox.name in names:
                sandbox.stop()
                removed += 1
        if not removed:
            return {"running": False}
        return {"running": False, "desktop_state_removed": True, "desktops_removed": removed}

    def run(self, command: list[str]) -> dict:
        self.check_engine()
        self.verify()
        output = self.docker_capture([
            "exec", self.name, "timeout", "--kill-after=2s", "10s", "agent-desktop", *command,
        ], timeout=15)
        try:
            envelope = json.loads(output)
        except (ValueError, UnicodeError):
            raise SandboxError("invalid_backend_output") from None
        if not isinstance(envelope, dict):
            raise SandboxError("invalid_backend_output")
        return envelope

    def build(self) -> None:
        self.check_engine()
        assert self.docker is not None
        # Stream the context on stdin. Confined Linux engines (such as the Docker snap)
        # have a private /tmp and cannot read a temporary directory on the host.
        result = subprocess.run(
            [self.docker, "build", "--tag", IMAGE, "-"], input=build_context(), check=False,
        )
        if result.returncode:
            raise SandboxError("image_build_failed")
