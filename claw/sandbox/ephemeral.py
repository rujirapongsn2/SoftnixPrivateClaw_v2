"""Tool-ephemeral sandbox: each shell command runs in a short-lived container.

The agent itself stays in the host process (multi-tenant); only risky tool
execution pays the container cost. `docker run --rm` with CPU/memory/pids
limits and a workspace bind mount. Falls back to a plain subprocess when the
sandbox is disabled.
"""

import asyncio
import os
import shlex
import signal
import uuid
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from claw.config import SandboxSettings

_OUTPUT_CAP = 20_000
# Where the user's workspace appears inside the sandbox. Paths under it are
# the model's own namespace, not the host's.
WORKSPACE_MOUNT = "/workspace"


def sandbox_user(setting: str, workspace: Path | None = None) -> str:
    """The `--user` value for a setting of "auto", "" or an explicit uid[:gid].

    "auto" runs as the server's own uid:gid. A server running as root (the
    docker-compose app image, a root systemd unit) creates root-owned
    workspaces, and `nobody` could not write to them, so it runs as the owner
    of the mounted workspace instead (capabilities are still dropped). Without
    a workspace (image probes) a root server uses 65534:65534 (nobody).
    """
    if setting != "auto":
        return setting
    uid, gid = os.getuid(), os.getgid()
    if uid != 0:
        return f"{uid}:{gid}"
    if workspace is not None:
        try:
            st = workspace.stat()
        except OSError:
            pass
        else:
            return f"{st.st_uid}:{st.st_gid}"
    return "65534:65534"


def hardening_flags(settings: SandboxSettings, workspace: Path | None = None) -> list[str]:
    """`docker run` flags that confine an ephemeral exec container.

    Read-only root filesystem (only /workspace and a fresh tmpfs /tmp are
    writable), every capability dropped, no setuid escalation, and a non-root
    user, so a command cannot change the image, read root-only files such as
    /etc/shadow, or keep state between runs. HOME and the caches point at /tmp
    because the read-only root has no writable home directory.
    The system-file guard (claw/tools/system_path_guard.py) is what refuses
    reading world-readable system files; this limits what slips past it.
    """
    if not getattr(settings, "hardened", True):
        return []
    flags = [
        "--read-only",
        "--tmpfs", f"/tmp:rw,exec,nosuid,nodev,size={getattr(settings, 'tmp_size', '512m')}",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "-e", "HOME=/tmp",
        "-e", "MPLCONFIGDIR=/tmp/.matplotlib",
        "-e", "XDG_CACHE_HOME=/tmp/.cache",
    ]
    user = sandbox_user(getattr(settings, "user", "auto"), workspace)
    if user:
        flags += ["--user", user]
    return flags


@dataclass(slots=True)
class SandboxResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    infrastructure_error: bool = False

    def render(self) -> str:
        parts = []
        if self.infrastructure_error:
            parts.append("Error: [sandbox_unavailable] Execution environment is unavailable; do not retry different commands.")
        elif self.exit_code != 0 or self.timed_out:
            parts.append("Error: command failed")
        if self.timed_out:
            parts.append("[command timed out]")
        if self.stdout:
            parts.append(self.stdout)
        if self.stderr:
            parts.append(f"[stderr]\n{self.stderr}")
        parts.append(f"[exit code: {self.exit_code}]")
        return "\n".join(parts)


_KILL_TIMEOUT_SECONDS = 10


class EphemeralSandbox:
    def __init__(self, settings: SandboxSettings):
        self.settings = settings

    async def run(self, command: str, workspace: Path) -> SandboxResult:
        # Named so a stop or timeout can kill the container itself: killing the
        # `docker run` client leaves the container running against the workspace.
        container = f"claw-sbx-{uuid.uuid4().hex[:16]}" if self.settings.enabled else None
        if container:
            argv = self._docker_argv(command, workspace, container)
        else:
            argv = ["/bin/sh", "-lc", command]

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=None if self.settings.enabled else str(workspace),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # Its own process group, so the whole tree can be killed, not just the shell.
                start_new_session=container is None,
            )
        except OSError as exc:
            return SandboxResult(-1, "", str(exc), infrastructure_error=True)
        timed_out = False
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=self.settings.timeout_seconds
            )
        except asyncio.TimeoutError:
            timed_out = True
            await self._terminate(proc, container)
            stdout_b, stderr_b = await proc.communicate()
            logger.warning("Sandbox command timed out after {}s", self.settings.timeout_seconds)
        except asyncio.CancelledError:
            if proc.returncode is None:
                await self._terminate(proc, container)
            await proc.communicate()
            raise

        return SandboxResult(
            exit_code=proc.returncode if proc.returncode is not None else -1,
            stdout=stdout_b.decode("utf-8", "replace")[-_OUTPUT_CAP:],
            stderr=stderr_b.decode("utf-8", "replace")[-_OUTPUT_CAP:],
            timed_out=timed_out,
            infrastructure_error=self.settings.enabled and proc.returncode == 125,
        )

    async def _terminate(self, proc: asyncio.subprocess.Process, container: str | None) -> None:
        if container:
            try:
                killer = await asyncio.create_subprocess_exec(
                    "docker", "kill", container,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    await asyncio.wait_for(killer.wait(), timeout=_KILL_TIMEOUT_SECONDS)
                except asyncio.TimeoutError:
                    killer.kill()
                    logger.warning("docker kill {} did not finish in time", container)
            except OSError as exc:
                logger.warning("Could not kill sandbox container {}: {}", container, exc)
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    def _docker_argv(self, command: str, workspace: Path, container: str | None = None) -> list[str]:
        s = self.settings
        return [
            "docker", "run", "--rm", "--pull=never",
            *(["--name", container] if container else []),
            "--network", s.network,
            "--cpus", str(s.cpu_limit),
            "--memory", s.memory_limit,
            "--pids-limit", str(s.pids_limit),
            *hardening_flags(s, workspace),
            "--workdir", WORKSPACE_MOUNT,
            "--mount", f"type=bind,source={workspace.resolve()},target={WORKSPACE_MOUNT}",
            s.image,
            "/bin/sh", "-lc", command,
        ]

    def describe(self) -> str:
        if not self.settings.enabled:
            return "local subprocess (sandbox disabled)"
        return (
            f"docker {self.settings.image} (cpu={self.settings.cpu_limit}, "
            f"mem={self.settings.memory_limit}, network={self.settings.network})"
        )


async def image_readiness_problem(settings: SandboxSettings, workspaces_root: Path | None = None) -> str | None:
    """Why the sandbox image can't serve a network=none sandbox, or None if it can.

    Checks every offline capability in claw.sandbox.capabilities. Only
    meaningful when the sandbox is enabled with network=none; returns None
    otherwise. Never raises. Advises a rebuild only when one would help.
    """
    if not settings.enabled or settings.network != "none":
        return None
    from claw.sandbox.capabilities import check_image

    result = await check_image(settings, workspaces_root)
    if result.ok:
        return None
    if result.needs_rebuild:
        return (
            f"{result.describe()}. A network=none sandbox cannot install these at run time; rebuild the image: "
            f"docker build -f docker/sandbox.Dockerfile -t {settings.image} ."
        )
    return f"{result.describe()}. Rebuilding the image will not fix this; check docker, the sandbox user and permissions."


def shell_quote(command: str) -> str:
    return shlex.quote(command)
