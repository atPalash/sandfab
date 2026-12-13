"""One job's PTY, child process, read-loop tee, and signal control.

`PtySession` owns everything about a single job's process: it spawns `bash -e`
on a pseudo-terminal, reaps the child through asyncio's child watcher, tees the
PTY output to `console.log` while fanning it out to bounded subscriber queues,
and forwards input, resize, and signals. The execution engine (runner.py)
orchestrates many of these; nothing about the surrounding pipeline lives here.
"""

import asyncio
import fcntl
import os
import pty
import signal
import struct
import termios
from pathlib import Path

from sandfab.config import QUEUE_MAX_BYTES, QUEUE_MAX_CHUNKS

# wchan names that identify a process blocked reading from its controlling tty.
_TTY_READ_WCHANS = {"n_tty_read", "tty_read", "read_chan"}

_READ_SIZE = 65536


def _make_controlling_tty() -> None:
    """Child preexec hook: make the already-open slave (fd 0) the ctty.

    `start_new_session=True` already made the child a session/group leader via
    `setsid()` before this runs, so calling `os.setsid()` again would raise
    EPERM and abort the spawn. Do only the TIOCSCTTY ioctl here.
    """
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _job_env(job_data_dir, extra_env=None) -> dict[str, str]:
    """A minimal, fully specified environment for a job's shell.

    `extra_env` carries the handoff variables (RESULT, INPUTS_DIR, INPUT_FILE,
    SANDFAB_JOB_DIR, ...) from context.prepare_job plus declared secrets.
    """
    data = str(job_data_dir)
    env = {
        # Match the container and interactive shell; job files still use PWD.
        "HOME": os.environ["HOME"],
        "PWD": data,
        "TMPDIR": "/tmp",
        # Include ~/.local/bin so user-installed CLIs (kiro-cli) are found.
        "PATH": "/home/sandfab/.local/bin:/usr/local/bin:/usr/bin:/bin:/opt/venv/bin",
        "TERM": "xterm-256color",
    }
    env.update(extra_env or {})
    return env


def _parse_state(stat_line: str) -> str:
    """Return the state field of a `/proc/<pid>/stat` line.

    The line is `pid (comm) state ppid ...` and `comm` may itself contain
    spaces and ')' (a process that renamed itself), so a naive whole-line split
    would read the wrong token. Splitting on the last ')' isolates the
    fixed-position fields that follow `comm`.
    """
    return stat_line.rpartition(")")[2].split()[0]


class _Subscriber:
    """One output consumer (a terminal attach): bounded queue + byte counter."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAX_CHUNKS)
        self.bytes = 0
        self.overflowed = False
        self.close_code: int | None = None
        self.closed = asyncio.Event()


class PtySession:
    def __init__(self, script, job_data_dir, control_dir, extra_env=None) -> None:
        self.script = list(script)
        self.job_data_dir = Path(job_data_dir)
        self.control_dir = Path(control_dir)
        self.extra_env = dict(extra_env or {})
        self.script_path = self.control_dir / "script.sh"
        self.log_path = self.control_dir / "console.log"

        self.exit_code: int | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._master_fd: int | None = None
        self._log_fd: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[_Subscriber] = set()

        self._exited = asyncio.Event()
        self._reaper: asyncio.Future | None = None

    # -- spawn -------------------------------------------------------------

    async def start(self) -> "PtySession":
        self.job_data_dir.mkdir(parents=True, exist_ok=True)
        self.control_dir.mkdir(parents=True, exist_ok=True)
        self.script_path.write_text("\n".join(self.script) + "\n", encoding="utf-8")

        master_fd, slave_fd = pty.openpty()
        self._master_fd = master_fd
        self._log_fd = os.open(
            str(self.log_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644
        )

        command = ["bash", "-e", str(self.script_path)]
        if os.environ.get("SANDFAB_JOB_NETWORK", "inherit").lower() == "none":
            # Network isolation is explicit at the process boundary.  The
            # deployment must provide unshare(1) with the required capability;
            # silently falling back would violate the default-deny policy.
            command = ["unshare", "--net", "--", *command]
        self._proc = await asyncio.create_subprocess_exec(
            *command,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=str(self.job_data_dir),
            start_new_session=True,
            preexec_fn=_make_controlling_tty,
            env=_job_env(self.job_data_dir, self.extra_env),
        )
        os.close(slave_fd)
        os.set_blocking(master_fd, False)

        self._loop = asyncio.get_running_loop()
        self._loop.add_reader(master_fd, self._on_readable)
        self._reaper = asyncio.ensure_future(self._reap())
        return self

    @property
    def pgid(self) -> int:
        return self._proc.pid

    # -- reaping / completion ---------------------------------------------

    async def _reap(self) -> None:
        rc = await self._proc.wait()  # resolves only on true process exit
        self.exit_code = rc
        self._exited.set()

    async def wait(self) -> int:
        """Block until the child process exits, returning its exit code.

        Resolves on process exit only, never on PTY EOF, and is re-awaitable
        after a cancelled await because it waits on an Event, not the
        underlying coroutine.
        """
        await self._exited.wait()
        return self.exit_code

    def drain(self) -> None:
        """Copy output still buffered in the PTY into console.log.

        The process can exit before the event loop has read its last bytes;
        call this after wait() so the log is complete before it is used.
        """
        while self._master_fd is not None:
            try:
                chunk = os.read(self._master_fd, _READ_SIZE)
            except OSError:  # BlockingIOError (nothing left) or EIO (closed)
                return
            if not chunk:
                return
            if self._log_fd is not None:
                try:
                    os.write(self._log_fd, chunk)
                except OSError:
                    pass
            self._fan_out(chunk)

    # -- read loop and tee -------------------------------------------------

    def _on_readable(self) -> None:
        try:
            chunk = os.read(self._master_fd, _READ_SIZE)
        except BlockingIOError:
            return
        except OSError:
            self._close_pty()
            return
        if not chunk:
            self._close_pty()
            return
        # One synchronous no-await stretch: durable record first, then fan-out.
        try:
            os.write(self._log_fd, chunk)
        except OSError:
            pass
        self._fan_out(chunk)

    def _fan_out(self, chunk: bytes) -> None:
        for sub in list(self._subscribers):
            if sub.overflowed:
                continue
            if sub.bytes + len(chunk) > QUEUE_MAX_BYTES or sub.queue.full():
                self._drop_subscriber(sub)
                continue
            try:
                sub.queue.put_nowait(chunk)
            except asyncio.QueueFull:
                self._drop_subscriber(sub)
                continue
            sub.bytes += len(chunk)

    def _drop_subscriber(self, sub: _Subscriber) -> None:
        sub.overflowed = True
        sub.close_code = 4408
        self._subscribers.discard(sub)
        sub.closed.set()

    # -- subscribers -------------------------------------------------------

    def subscribe(self) -> _Subscriber:
        sub = _Subscriber()
        self._subscribers.add(sub)
        return sub

    def unsubscribe(self, sub: _Subscriber) -> None:
        self._subscribers.discard(sub)

    # -- input / resize / signals -----------------------------------------

    def write(self, data: bytes) -> None:
        if self._master_fd is None:
            return
        # Recorded so its echo can be removed from context passed downstream.
        try:
            with open(self.control_dir / "input.log", "ab") as fh:
                fh.write(data)
        except OSError:
            pass
        os.write(self._master_fd, data)

    def resize(self, rows: int, cols: int) -> None:
        if not (1 <= rows <= 1000 and 1 <= cols <= 1000):
            return
        if self._master_fd is None:
            return
        fcntl.ioctl(
            self._master_fd,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", rows, cols, 0, 0),
        )

    def stop(self) -> None:
        self._killpg(signal.SIGSTOP)

    def cont(self) -> None:
        self._killpg(signal.SIGCONT)

    def kill(self) -> None:
        """Terminate the job shell and descendants, including detached groups."""
        self._killpg(signal.SIGKILL)
        root = self._proc.pid if self._proc is not None else None
        if root is None:
            return
        descendants: dict[int, list[int]] = {}
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/stat", encoding="utf-8") as fh:
                    fields = fh.read().rpartition(")")[2].split()
                descendants.setdefault(int(fields[1]), []).append(int(entry))
            except (OSError, IndexError, ValueError):
                continue
        pending = [root]
        while pending:
            parent = pending.pop()
            for child in descendants.get(parent, ()):
                pending.append(child)
                try:
                    os.kill(child, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def _killpg(self, sig: int) -> None:
        try:
            os.killpg(self._proc.pid, sig)
        except ProcessLookupError:
            pass

    # -- teardown ----------------------------------------------------------

    def _close_pty(self) -> None:
        if self._master_fd is not None:
            if self._loop is not None:
                try:
                    self._loop.remove_reader(self._master_fd)
                except (ValueError, OSError):
                    pass
            try:
                os.close(self._master_fd)
            except OSError:
                pass
            self._master_fd = None
        if self._log_fd is not None:
            try:
                os.close(self._log_fd)
            except OSError:
                pass
            self._log_fd = None

    def close(self) -> None:
        """Tree-clear teardown: close the PTY and remove the reader."""
        self._close_pty()

    # -- wait-detection (best-effort) -------------------------------------

    def is_waiting_on_input(self) -> bool:
        if self._master_fd is None:
            return False
        try:
            pgrp = os.tcgetpgrp(self._master_fd)
        except OSError:
            return False
        return self._pid_waiting(pgrp)

    def _pid_waiting(self, pid: int) -> bool:
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
                state = _parse_state(fh.read())
            with open(f"/proc/{pid}/wchan", encoding="utf-8") as fh:
                wchan = fh.read().strip()
        except (OSError, IndexError):
            return False
        return state == "S" and wchan in _TTY_READ_WCHANS
