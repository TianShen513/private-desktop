"""Cross-platform launcher. MCP stdout is reserved for protocol messages."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from . import __version__
from .sandbox import MAX_AGENTS, Sandbox, SandboxError

MESSAGES = {
    "docker_not_installed": "Install Docker (Docker Desktop on macOS/Windows, Docker Engine on Linux) and start it, then retry.",
    "process_failed": "Docker could not complete the operation. Check the Docker engine is running.",
    "process_unavailable": "Docker could not be started. Check your installation.",
    "process_timeout": "Docker timed out. Check the Docker engine and retry.",
    "output_limit": "A backend response exceeded the permitted size.",
    "linux_containers_required": "Switch Docker Desktop to Linux containers.",
    "remote_docker_not_allowed": "Select a local Docker context; remote Docker is disabled.",
    "docker_not_running": ("The Docker engine is not running. Start Docker Desktop, or on Linux run "
                           "'systemctl --user start docker' (rootless) or 'sudo systemctl start docker'."),
    "docker_permission_denied": ("This user cannot open the Docker socket. On Linux, use rootless Docker "
                                 "or join the docker group, then log in again. See README, Linux hosts."),
    "resource_limits_unavailable": ("Docker cannot enforce CPU, memory, and process limits here. For rootless "
                                    "Docker, delegate cgroup v2 controllers. See README, Linux hosts."),
    "podman_not_supported": "Podman is not supported yet. Install Docker Engine (rootless works).",
    "sandbox_not_running": "Run private-desktop build, then private-desktop start.",
    "start_failed_build_image_first": "Run private-desktop build before starting the desktop.",
    "desktop_start_timeout": "The desktop did not become ready. Stop it and rebuild the image.",
    "desktop_display_failed": "The desktop's display or session bus did not start. Retry; rebuild the image if it repeats.",
    "desktop_window_manager_failed": "The desktop's window manager did not start. Retry; rebuild the image if it repeats.",
    "desktop_accessibility_failed": "The demo app did not register for accessibility. Retry; rebuild the image if it repeats.",
    "desktop_process_exited": "A desktop process stopped while starting. Retry; rebuild the image if it repeats.",
    "desktop_out_of_memory": "The desktop ran out of memory while starting. Give Docker more memory.",
    "desktop_exited_during_startup": "The desktop stopped while starting. Retry; rebuild the image if it repeats.",
    "unsafe_container_configuration": "The container failed isolation checks. Stop and recreate it.",
    "unowned_container": "The container is not owned by this launcher. It was left untouched.",
    "unsafe_state_directory": "Use a private directory you own for PRIVATE_DESKTOP_HOME (mode 700 on Unix).",
    "unsafe_owner_file": "The local launcher ownership file is invalid. Review ~/.private-desktop/owner.",
    "image_build_failed": "The image build failed. Check the build output and your network connection.",
    "invalid_backend_output": "The desktop returned an invalid response.",
    "invalid_agent_count": f"Use --agents with a number from 1 to {MAX_AGENTS}.",
    "insufficient_engine_memory": ("Docker does not have 1 GB of memory for each desktop. Use fewer "
                                   "--agents, or give Docker more memory."),
}


def write_json(value: dict) -> None:
    print(json.dumps(value, ensure_ascii=True, separators=(",", ":")))


def client_config(agents: int = 1) -> dict:
    invocation = Path(sys.argv[0])
    arguments = ([str(invocation.resolve()), "mcp"] if invocation.suffix == ".pyz"
                 else ["-m", "private_desktop", "mcp"])
    if agents > 1:
        arguments += ["--agents", str(agents)]
    return {"mcpServers": {"private-desktop": {"command": sys.executable, "args": arguments}}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="private-desktop", description="An offline desktop with filtered agent access.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("command", choices=[
        "doctor", "build", "start", "status", "stop", "mcp", "demo", "client-config",
    ])
    parser.add_argument(
        "--agents", type=int, default=1, metavar="N",
        help=f"number of agents, each with its own isolated desktop (1 to {MAX_AGENTS}; default 1)",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.agents <= MAX_AGENTS:
        parser.error(MESSAGES["invalid_agent_count"])
    if args.command == "client-config":
        write_json(client_config(args.agents))
        return 0
    try:
        sandbox = Sandbox()
        # Desktop 1 is the original single desktop; each further agent gets its own container.
        sandboxes = [sandbox] + [Sandbox(sandbox.directory, index) for index in range(2, args.agents + 1)]
        if args.command == "mcp":
            from .gateway import Gateway
            Gateway(sandboxes).serve()
        elif args.command == "build":
            sandbox.build()
            write_json({"ok": True, "image_built": True})
        elif args.command == "doctor":
            sandbox.check_engine()
            write_json({"ok": True, "python": ".".join(map(str, sys.version_info[:3])),
                        "docker": "local-linux", "version": __version__})
        elif args.command == "stop":
            # Always removes every owned desktop, so none is left behind by a smaller --agents.
            write_json({"ok": True, **sandbox.stop_all()})
        elif args.command in ("start", "status"):
            if args.command == "start" and args.agents > 1:
                sandbox.check_engine()
                sandbox.check_capacity(args.agents)
            results = [getattr(item, args.command)() for item in sandboxes]
            write_json({"ok": True, **results[0], **({"desktops": args.agents} if args.agents > 1 else {})})
        elif args.command == "demo":
            from .gateway import Gateway
            gateway = Gateway(sandbox)
            # The demo deliberately uses the same boundary as a remote MCP client.
            result = gateway.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                     "params": {"name": "desktop_snapshot", "arguments": {}}})
            write_json(result)
            if not result or "error" in result or result.get("result", {}).get("isError"):
                return 1
    except KeyboardInterrupt:
        return 130
    except (SandboxError, OSError, ValueError) as exc:
        code = str(exc) if isinstance(exc, SandboxError) else "local_operation_failed"
        message = MESSAGES.get(code, "The operation failed. No backend output was forwarded.")
        print(f"private-desktop: {message}", file=sys.stderr)
        return 1
    return 0
