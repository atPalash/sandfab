"""Interactive container shell PTY sessions for the Sandfab Terminals view.

Each `ShellSession` spawns a login `bash -l` on a pseudo-terminal rooted in
`config.WORK_ROOT`, keeps a bounded in-memory scrollback buffer so switching
browser tabs or views replays recent output, and fans out live output to
WebSocket subscribers. `ShellManager` tracks multiple concurrent sessions per
FastAPI app instance and cleans them up on shutdown.
"""

import asyncio
import fcntl
import os
import pty
import signal
import struct
import termios
import time
import uuid
from collections import deque
from pathlib import Path

from sandfab import config
from sandfab.terminal.pty import _READ_SIZE, _make_controlling_tty, _Subscriber

SCROLLBACK_MAX_BYTES = 256 * 1024
MAX_SHELL_SESSIONS = 12


def _shell_env(cwd: Path) -> dict[str, str]:
    """Environment for an interactive container shell."""
    env = dict(os.environ)
    env.setdefault("HOME", os.environ.get("HOME", "/home/sandfab"))
    env["PWD"] = str(cwd)
    env["TERM"] = "xterm-256color"
    env["COLORTERM"] = "truecolor"
    # Ensure user-installed CLIs and venv tools are on PATH.
    path_parts = [
        "/home/sandfab/.local/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/opt/venv/bin",
    ]
    existing = env.get("PATH", "")
    for part in existing.split(":"):
        if part and part not in path_parts:
            path_parts.append(part)
    env["PATH"] = ":".join(path_parts)
    return env


class ShellSession:
    """One interactive login shell backed by a real PTY."""

    def __init__(self, session_id: str, name: str, cwd: Path | None = None) -> None:
        self.id = session_id
        self.name = name
        self.cwd = Path(cwd) if cwd is not None else config.WORK_ROOT
        self.created_at = time.time()

        self.exit_code: int | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._master_fd: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[_Subscriber] = set()
        self._scrollback: deque[bytes] = deque()
        self._scrollback_bytes = 0
        self._exited = asyncio.Event()
        self._reaper: asyncio.Future | None = None

    @property
    def is_alive(self) -> bool:
        return self._proc is not None and self.exit_code is None

    @property
    def status(self) -> str:
        if self._proc is None:
            return "starting"
        return "running" if self.exit_code is None else "exited"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "status": self.status,
            "exit_code": self.exit_code,
            "cwd": str(self.cwd),
            "created_at": self.created_at,
        }

    async def start(self) -> "ShellSession":
        self.cwd.mkdir(parents=True, exist_ok=True)
        master_fd, slave_fd = pty.openpty()
        self._master_fd = master_fd
        try:
            self._proc = await asyncio.create_subprocess_exec(
                "bash",
                "-l",
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                cwd=str(self.cwd),
                start_new_session=True,
                preexec_fn=_make_controlling_tty,
                env=_shell_env(self.cwd),
            )
        except Exception:
            os.close(slave_fd)
            os.close(master_fd)
            self._master_fd = None
            raise

        os.close(slave_fd)
        os.set_blocking(master_fd, False)

        self._loop = asyncio.get_running_loop()
        self._loop.add_reader(master_fd, self._on_readable)
        self._reaper = asyncio.ensure_future(self._reap())
        return self

    async def _reap(self) -> None:
        assert self._proc is not None
        rc = await self._proc.wait()
        self.exit_code = rc
        self._exited.set()
        self._close_master()

    async def wait(self) -> int:
        await self._exited.wait()
        return self.exit_code if self.exit_code is not None else -1

    def _append_scrollback(self, data: bytes) -> None:
        self._scrollback.append(data)
        self._scrollback_bytes += len(data)
        while self._scrollback_bytes > SCROLLBACK_MAX_BYTES and self._scrollback:
            dropped = self._scrollback.popleft()
            self._scrollback_bytes -= len(dropped)

    def get_scrollback(self) -> bytes:
        return b"".join(self._scrollback)

    def clear_scrollback(self) -> None:
        self._scrollback.clear()
        self._scrollback_bytes = 0

    def _on_readable(self) -> None:
        if self._master_fd is None:
            return
        try:
            data = os.read(self._master_fd, _READ_SIZE)
        except OSError:
            data = b""
        if not data:
            self._remove_reader()
            return

        self._append_scrollback(data)
        for sub in list(self._subscribers):
            if sub.overflowed:
                continue
            if sub.queue.full() or sub.bytes + len(data) > config.QUEUE_MAX_BYTES:
                sub.overflowed = True
                sub.close_code = 4408
                sub.closed.set()
                self._subscribers.discard(sub)
                continue
            sub.queue.put_nowait(data)
            sub.bytes += len(data)

    def subscribe(self) -> _Subscriber:
        sub = _Subscriber()
        self._subscribers.add(sub)
        return sub

    def unsubscribe(self, sub: _Subscriber) -> None:
        self._subscribers.discard(sub)

    def write(self, data: bytes) -> None:
        if self._master_fd is None or not data:
            return
        try:
            os.write(self._master_fd, data)
        except OSError:
            pass

    def resize(self, rows: int, cols: int) -> None:
        if self._master_fd is None or rows <= 0 or cols <= 0:
            return
        winsize = struct.pack("HHHH", rows, cols, 0, 0)
        try:
            fcntl.ioctl(self._master_fd, termios.TIOCSWINSZ, winsize)
        except OSError:
            pass

    def _remove_reader(self) -> None:
        if self._loop is not None and self._master_fd is not None:
            try:
                self._loop.remove_reader(self._master_fd)
            except (OSError, RuntimeError, ValueError):
                return

    def _close_master(self) -> None:
        self._remove_reader()
        if self._master_fd is not None:
            fd = self._master_fd
            self._master_fd = None
            try:
                os.close(fd)
            except OSError:
                pass

    def terminate(self) -> None:
        """Terminate the shell process group and release the PTY."""
        if self._proc is not None and self.exit_code is None:
            pgid = self._proc.pid
            for sig in (signal.SIGHUP, signal.SIGKILL):
                try:
                    os.killpg(pgid, sig)
                except ProcessLookupError:
                    break
                except OSError:
                    pass
        self._close_master()
        if self._reaper is not None and not self._reaper.done():
            self._reaper.cancel()


class ShellManager:
    """Tracks multiple interactive container shell sessions."""

    def __init__(self, max_sessions: int = MAX_SHELL_SESSIONS) -> None:
        self._sessions: dict[str, ShellSession] = {}
        self._counter = 0
        self.max_sessions = max_sessions

    def list_sessions(self) -> list[dict]:
        return [s.to_dict() for s in self._sessions.values()]

    def get(self, session_id: str) -> ShellSession | None:
        return self._sessions.get(session_id)

    def _sanitize_name(self, name: str | None) -> str:
        cleaned = (name or "").strip()
        if cleaned:
            return cleaned[:48]
        self._counter += 1
        return f"terminal-{self._counter}"

    async def create(self, name: str | None = None) -> ShellSession:
        if len(self._sessions) >= self.max_sessions:
            raise RuntimeError(
                f"Maximum of {self.max_sessions} terminal sessions reached"
            )
        session_id = uuid.uuid4().hex[:10]
        label = self._sanitize_name(name)
        session = ShellSession(session_id=session_id, name=label, cwd=config.WORK_ROOT)
        await session.start()
        self._sessions[session_id] = session
        return session

    def rename(self, session_id: str, name: str) -> ShellSession | None:
        session = self._sessions.get(session_id)
        if session is None:
            return None
        cleaned = name.strip()
        if not cleaned:
            raise ValueError("Terminal name must not be empty")
        session.name = cleaned[:48]
        return session

    async def restart(self, session_id: str) -> ShellSession | None:
        old = self._sessions.get(session_id)
        if old is None:
            return None
        old.terminate()
        fresh = ShellSession(session_id=session_id, name=old.name, cwd=config.WORK_ROOT)
        await fresh.start()
        # Preserve insertion order by updating in place.
        self._sessions[session_id] = fresh
        return fresh

    def delete(self, session_id: str) -> bool:
        session = self._sessions.pop(session_id, None)
        if session is None:
            return False
        session.terminate()
        return True

    def close_all(self) -> None:
        for session in list(self._sessions.values()):
            session.terminate()
        self._sessions.clear()
