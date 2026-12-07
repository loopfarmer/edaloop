"""A headless `kicad-cli api-server`, started in its own process group and stopped with the whole group.

Shared by `toolchain.ipc_session` and `kicad_ipc_ops.board_at`; standard library only, as kicad_ipc_ops runs under
kicad-python's interpreter. A kicad-cli can be a shell wrapper that runs the real binary as a child without `exec`, as the
KiCad nightly PPA's /usr/bin/kicad-cli-nightly does. Stopping only the process we launched would kill the shell and leave
the real server running, so every signal here goes to the group.
"""
from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

SOCKET_DIR = Path(tempfile.gettempdir()) / "kicad" / "edaloop-ipc"


def _signal_group(pgid: int, sig: int) -> bool:
    """Send `sig` to the group; False once no process is left in it."""
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return False
    except PermissionError:     # macOS answers EPERM for a group holding only zombies
        return False
    return True


def _group_gone(pgid: int, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while _signal_group(pgid, 0):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def stop(proc: subprocess.Popen, timeout_s: float = 5.0) -> None:
    """Stop the server and everything it started: SIGTERM to its process group, then SIGKILL to what's left.

    A child orphaned by the wrapper keeps the group alive, so the group is signalled even after the wrapper has exited.
    A zombie child still counts until its new parent reaps it, so after SIGKILL the wait is bounded and not an error."""
    if os.name != "posix":   # no process groups: stop what we launched
        proc.terminate()
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=timeout_s)
        return
    pgid = proc.pid          # start_new_session=True made it the group's leader
    _signal_group(pgid, signal.SIGTERM)
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        pass
    if not _group_gone(pgid, timeout_s):
        _signal_group(pgid, signal.SIGKILL)
        _group_gone(pgid, timeout_s)
    if proc.poll() is None:
        proc.wait(timeout=timeout_s)


@contextmanager
def serve(kicad_cli: str, ping, timeout_s: float = 30.0):
    """Run `kicad_cli api-server` on a fresh socket until the block ends, and yield its `ipc://` URL.

    `ping(url)` says whether the server answers; it's asked once the socket file exists. A server that exits first, or
    doesn't answer in `timeout_s`, raises with the last lines it printed."""
    SOCKET_DIR.mkdir(parents=True, exist_ok=True)
    sock_path = SOCKET_DIR / f"edaloop-{os.getpid()}-{uuid.uuid4().hex[:8]}.sock"
    sock_path.unlink(missing_ok=True)
    sock_url = f"ipc://{sock_path}"
    proc = subprocess.Popen([kicad_cli, "api-server", "--socket", str(sock_path)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1,
                            start_new_session=True)
    logs: list[str] = []

    def _drain():
        for line in proc.stdout:
            logs.append(line.rstrip("\n"))

    threading.Thread(target=_drain, daemon=True).start()
    try:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"kicad-cli api-server exited ({proc.returncode}): {' | '.join(logs[-5:])}")
            if sock_path.exists() and ping(sock_url):
                break
            time.sleep(0.05)
        else:
            raise TimeoutError(f"Timed out waiting for kicad-cli api-server socket at {sock_path}: {' | '.join(logs[-5:])}")
        yield sock_url
    finally:
        stop(proc)
        try:
            sock_path.unlink(missing_ok=True)
        except OSError:
            pass
