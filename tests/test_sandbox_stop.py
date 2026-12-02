import asyncio
import os

from claw.config import SandboxSettings
from claw.sandbox import ephemeral
from claw.sandbox.ephemeral import EphemeralSandbox


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def test_cancel_kills_the_whole_local_process_tree(tmp_path):
    sandbox = EphemeralSandbox(SandboxSettings(enabled=False, timeout_seconds=60))
    run = asyncio.create_task(sandbox.run("sleep 30 & echo $! > child.pid; wait", tmp_path))
    pid_file = tmp_path / "child.pid"
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text().strip():
            break
        await asyncio.sleep(0.02)
    child = int(pid_file.read_text())

    run.cancel()
    try:
        # A surviving child holds the output pipe open, so a stop would hang until it exits.
        await asyncio.wait_for(run, 5)
    except asyncio.CancelledError:
        pass

    for _ in range(50):
        if not _alive(child):
            break
        await asyncio.sleep(0.02)
    assert not _alive(child)


class _HangingProc:
    pid = 0
    returncode = None

    async def communicate(self):
        if self.returncode is None:
            await asyncio.Event().wait()
        return b"", b""

    def kill(self):
        self.returncode = -9


class _Killer:
    async def wait(self):
        return 0


async def test_cancel_kills_the_container_not_just_the_docker_client(tmp_path, monkeypatch):
    calls: list[tuple[str, ...]] = []

    async def fake_exec(*argv, **kwargs):
        calls.append(argv)
        return _HangingProc() if argv[1] == "run" else _Killer()

    monkeypatch.setattr(ephemeral.asyncio, "create_subprocess_exec", fake_exec)
    sandbox = EphemeralSandbox(SandboxSettings(enabled=True, timeout_seconds=60))
    run = asyncio.create_task(sandbox.run("sleep 30", tmp_path))
    await asyncio.sleep(0.01)

    run.cancel()
    try:
        await run
    except asyncio.CancelledError:
        pass

    run_argv, kill_argv = calls
    name = run_argv[run_argv.index("--name") + 1]
    assert name.startswith("claw-sbx-")
    assert kill_argv == ("docker", "kill", name)
