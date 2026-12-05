"""Terminal pipeline view: run a pipeline and watch it in the terminal.

Renders a GitLab-CI-like status dashboard (stages top to bottom, jobs with a
coloured status glyph and elapsed time) that redraws in place as the asyncio
engine advances. Select a job and press Enter to *attach* its PTY to this
terminal — raw passthrough both ways, so interactive jobs can prompt — and
press Ctrl-A then d to detach back to the dashboard. No web server, no browser.

When stdin/stdout is not a TTY the dashboard is replaced by a plain line log so
`sandfab <pipeline> run` stays usable in scripts. Interactive runs are hosted in tmux;
Ctrl-A then d returns from a job to the dashboard, or detaches the whole
pipeline when already on the dashboard.
"""

import asyncio
import os
import signal
import shutil
import subprocess
import sys
import termios
import time
import tty

from sandfab import config, registry, runner
from sandfab.states import JobStatus, PipelineStatus

# -- rendering vocabulary --------------------------------------------------

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
REV = "\x1b[7m"

_COLOR = {
    JobStatus.SUCCESS: "\x1b[32m",
    JobStatus.FAILED: "\x1b[31m",
    JobStatus.RUNNING: "\x1b[34m",
    JobStatus.WAIT: "\x1b[33m",
    JobStatus.PENDING: "\x1b[90m",
    JobStatus.SKIPPED: "\x1b[90m",
    JobStatus.TIMEDOUT: "\x1b[35m",
}
_GLYPH = {
    JobStatus.SUCCESS: "\u2713",    # check
    JobStatus.FAILED: "\u2717",     # cross
    JobStatus.WAIT: "\u2016",       # pause
    JobStatus.PENDING: "\u25cb",    # hollow circle
    JobStatus.SKIPPED: "\u00bb",    # »
    JobStatus.TIMEDOUT: "\u29d7",   # hourglass-ish
}
_PIPE_COLOR = {
    PipelineStatus.RUNNING: "\x1b[34m",
    PipelineStatus.SUCCESS: "\x1b[32m",
    PipelineStatus.FAILED: "\x1b[31m",
    PipelineStatus.TIMEDOUT: "\x1b[35m",
    PipelineStatus.CANCELLED: "\x1b[31m",
}
_SPINNER = "\u280b\u2819\u2839\u2838\u283c\u2834\u2826\u2827\u2807\u280f"

_CTRL_RBRACKET = 0x1d  # Ctrl-] (works on US layouts)
_PREFIX = 0x01         # Ctrl-A, the screen-style detach prefix (layout-safe)
_DETACH_KEY = ord("d")  # Ctrl-A then d detaches


def _fmt_elapsed(seconds: float) -> str:
    if seconds < 0:
        return ""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    return f"{s // 60}m{s % 60:02d}s"


class TerminalUI:
    def __init__(self, run: "runner.RunState") -> None:
        self.run = run
        self.mode = "dash"           # "dash" | "attach"
        self.jobs = [job for stage in run.stages for job in stage.jobs]
        self.sel = 0
        self.frame = 0
        self.flash = ""
        self.stop = False
        self.aborted = False

        self.finished = False
        self.quit_event = asyncio.Event()
        self.prefix_pending = False

        self.attach_job = None
        self.attach_sub = None
        self.out_task = None

        self.fd = sys.stdin.fileno()
        self._saved = termios.tcgetattr(self.fd)
        self.loop = asyncio.get_running_loop()

    # -- terminal setup ----------------------------------------------------

    def setup(self) -> None:
        self._write("\x1b[?1049h\x1b[?25l")  # alt screen, hide cursor
        tty.setcbreak(self.fd)
        self.loop.add_reader(self.fd, self.on_stdin)
        try:
            self.loop.add_signal_handler(signal.SIGWINCH, self._on_winch)
        except (NotImplementedError, ValueError):
            pass

    def teardown(self) -> None:
        try:
            self.loop.remove_reader(self.fd)
        except (ValueError, OSError):
            pass
        try:
            self.loop.remove_signal_handler(signal.SIGWINCH)
        except (NotImplementedError, ValueError):
            pass
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self._saved)
        self._write("\x1b[?25h\x1b[?1049l")  # show cursor, leave alt screen

    def _write(self, s: str) -> None:
        os.write(1, s.encode("utf-8", "replace"))

    def _set_tmux_prefix(self, prefix: str, detach_key: bool) -> None:
        """Avoid tmux consuming Ctrl-A d while a job is attached."""
        if "TMUX" not in os.environ or shutil.which("tmux") is None:
            return
        subprocess.run(
            ["tmux", "set-option", "-t", os.environ.get("TMUX_PANE", ""),
             "prefix", prefix],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        command = ["tmux", "bind-key", "-T", "prefix", "d", "detach-client"]
        if not detach_key:
            command = ["tmux", "unbind-key", "-T", "prefix", "d"]
        subprocess.run(
            command,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    # -- dashboard rendering ----------------------------------------------

    def render(self) -> None:
        if self.mode != "dash":
            return
        spin = _SPINNER[self.frame % len(_SPINNER)]
        out = ["\x1b[H"]
        pc = _PIPE_COLOR.get(self.run.status, "")
        out.append(
            f"{BOLD}sandfab{RESET}  pipeline "
            f"\x1b[36m{self.run.pipeline_name}{RESET}   "
            f"{pc}{BOLD}{self.run.status.value}{RESET}\x1b[K\r\n\r\n"
        )
        idx = 0
        for stage in self.run.stages:
            out.append(f"{DIM}\u25be {stage.name.upper()}{RESET}\x1b[K\r\n")
            for job in stage.jobs:
                color = _COLOR.get(job.status, "")
                if job.status == JobStatus.RUNNING:
                    glyph = f"{color}{spin}{RESET}"
                else:
                    glyph = f"{color}{_GLYPH.get(job.status, ' ')}{RESET}"
                if job.started_at:
                    end = job.finished_at or time.time()
                    elapsed = _fmt_elapsed(end - job.started_at)
                else:
                    elapsed = ""
                name = job.name[:22]
                row = (
                    f" {glyph} {name:<22} "
                    f"{color}{job.status.value:<8}{RESET} {DIM}{elapsed}{RESET}"
                )
                marker = "\u276f" if idx == self.sel else " "
                if idx == self.sel:
                    out.append(f"  {marker}{REV}{row}{RESET}\x1b[K\r\n")
                else:
                    out.append(f"  {marker}{row}\x1b[K\r\n")
                idx += 1
            out.append("\x1b[K\r\n")
        if self.finished:
            hint = (f"{pc}{BOLD}finished: {self.run.status.value}{RESET}{DIM}"
                    "  \u00b7  \u2191/\u2193 select \u00b7 Enter view job")
        else:
            hint = DIM + "\u2191/\u2193 select \u00b7 Enter attach"
        out.append(f"{hint}{RESET}\x1b[K\r\n")
        if self.flash:
            out.append(f"\x1b[33m{self.flash}{RESET}\x1b[K\r\n")
        out.append("\x1b[J")
        self._write("".join(out))

    async def render_loop(self) -> None:
        while not self.stop:
            if self.mode == "dash":
                runner.poll_wait_states(self.run)
                self.frame += 1
                self.render()
            await asyncio.sleep(0.15)
        if self.mode == "dash":
            self.render()

    # -- input dispatch ----------------------------------------------------

    def on_stdin(self) -> None:
        try:
            data = os.read(self.fd, 4096)
        except OSError:
            return
        if not data:
            return
        if self.mode == "attach":
            self._attach_input(data)
        else:
            self._dash_input(data)

    def _dash_input(self, data: bytes) -> None:
        if data in (b"\x1b[A", b"k"):            # up
            self.sel = max(0, self.sel - 1)
            self.flash = ""
            self.render()
        elif data in (b"\x1b[B", b"j"):          # down
            self.sel = min(len(self.jobs) - 1, self.sel + 1)
            self.flash = ""
            self.render()
        elif data in (b"\r", b"\n"):             # attach
            self._attach(self.jobs[self.sel])
        elif data == b"\x03":                    # Ctrl-C cancels
            self._abort()
            self.quit_event.set()

    def _attach_input(self, data: bytes) -> None:
        """Forward keystrokes to the job; detach on Ctrl-A d (or Ctrl-]).

        Ctrl-A is a screen-style prefix: Ctrl-A then d detaches, Ctrl-A then any
        other key forwards a literal Ctrl-A plus that key to the job, so the
        job never loses Ctrl-A. Both the prefix and the plain Ctrl-] escape are
        layout tolerant — Ctrl-A always works; Ctrl-] only on US keyboards.
        """
        job = self.attach_job
        pty = job.pty if job is not None else None
        for byte in data:
            if self.prefix_pending:
                self.prefix_pending = False
                if byte == _DETACH_KEY:
                    self._detach()
                    return
                if pty is not None:
                    pty.write(bytes([_PREFIX, byte]))
            elif byte == _PREFIX:
                self.prefix_pending = True
            elif byte == _CTRL_RBRACKET:
                self._detach()
                return
            elif pty is not None:
                pty.write(bytes([byte]))

    # -- attach / detach ---------------------------------------------------

    def _attach(self, job) -> None:
        if job.pty is None:
            self.flash = f"{job.stage}/{job.name}: no terminal (status {job.status.value})"
            self.render()
            return
        self.mode = "attach"
        self.attach_job = job
        self._set_tmux_prefix("C-b", detach_key=False)
        tty.setraw(self.fd)
        self._write("\x1b[2J\x1b[H")
        self._write(
            f"\x1b[7m-- attached to {job.stage}/{job.name}  "
            f"(Ctrl-A then d to detach) --\x1b[0m\r\n"
        )
        # Subscribe BEFORE reading the log, with no await in between, so no
        # output chunk is lost or duplicated across the replay->live handoff.
        sub = job.pty.subscribe()
        self.attach_sub = sub
        try:
            with open(job.log_path, "rb") as fh:
                os.write(1, fh.read())
        except OSError:
            pass
        self._send_winsize()
        self.out_task = asyncio.ensure_future(self._drain(sub))

    async def _drain(self, sub) -> None:
        try:
            while True:
                chunk = await sub.queue.get()
                os.write(1, chunk)
        except asyncio.CancelledError:
            pass

    def _detach(self) -> None:
        if self.mode != "attach":
            return
        if self.out_task is not None:
            self.out_task.cancel()
            self.out_task = None
        if self.attach_job is not None and self.attach_sub is not None \
                and self.attach_job.pty is not None:
            self.attach_job.pty.unsubscribe(self.attach_sub)
        self.attach_sub = None
        self.attach_job = None
        self.prefix_pending = False
        self.mode = "dash"
        self._set_tmux_prefix("C-a", detach_key=True)
        tty.setcbreak(self.fd)
        self._write("\x1b[2J")
        self.render()

    # -- resize / abort ----------------------------------------------------

    def _send_winsize(self) -> None:
        if self.attach_job is None or self.attach_job.pty is None:
            return
        try:
            size = os.get_terminal_size(1)
        except OSError:
            return
        self.attach_job.pty.resize(size.lines, size.columns)

    def _on_winch(self) -> None:
        if self.mode == "attach":
            self._send_winsize()

    def _abort(self) -> None:
        self.aborted = True
        self.run.status = PipelineStatus.CANCELLED
        for job in self.jobs:
            if job.pty is not None:
                job.pty.kill()
        if self.run.task is not None and not self.run.task.done():
            self.run.task.cancel()
        self.stop = True


# -- entry points ----------------------------------------------------------


def _exit_code(run: "runner.RunState") -> int:
    if run.status == PipelineStatus.SUCCESS:
        return 0
    if run.status == PipelineStatus.CANCELLED:
        return 130
    if run.status == PipelineStatus.TIMEDOUT:
        return 124
    return 1


async def _drive(run: "runner.RunState", start_index: int = 0) -> None:
    runner.start_run(run, start_index=start_index)
    try:
        await run.task
    except asyncio.CancelledError:
        pass  # timeout (status TIMEDOUT) or abort


async def run_interactive(
    run: "runner.RunState", start_index: int = 0, wait_for_quit: bool = True
) -> int:
    ui = TerminalUI(run)
    ui.setup()
    render = asyncio.ensure_future(ui.render_loop())
    try:
        await _drive(run, start_index=start_index)
        if not ui.aborted and wait_for_quit:
            # Keep the final dashboard on screen so the run is readable (and
            # jobs can still be attached) until the user presses q.
            ui.finished = True
            await ui.quit_event.wait()
    finally:
        if ui.mode == "attach":
            ui._detach()
        ui.stop = True
        await render
        ui.teardown()
    if ui.aborted:
        print(f"aborted: {run.pipeline_name}")
        return 130
    print(f"{run.pipeline_name}: {run.status.value}")
    return _exit_code(run)


async def run_plain(run: "runner.RunState", start_index: int = 0) -> int:
    """Non-TTY fallback: print each job state change, no attach."""
    last: dict[tuple[str, str], JobStatus] = {}

    async def watch() -> None:
        while True:
            runner.poll_wait_states(run)
            for stage in run.stages:
                for job in stage.jobs:
                    key = (job.stage, job.name)
                    if last.get(key) != job.status:
                        last[key] = job.status
                        print(f"[{job.stage}/{job.name}] {job.status.value}", flush=True)
            await asyncio.sleep(0.2)

    watcher = asyncio.ensure_future(watch())
    await _drive(run, start_index=start_index)
    watcher.cancel()
    # final sweep
    for stage in run.stages:
        for job in stage.jobs:
            key = (job.stage, job.name)
            if last.get(key) != job.status:
                print(f"[{job.stage}/{job.name}] {job.status.value}", flush=True)
    print(f"{run.pipeline_name}: {run.status.value}", flush=True)
    return _exit_code(run)


async def run_pipeline(
    run: "runner.RunState", start_index: int = 0, wait_for_quit: bool = True
) -> int:
    if sys.stdin.isatty() and sys.stdout.isatty():
        return await run_interactive(
            run, start_index=start_index, wait_for_quit=wait_for_quit
        )
    return await run_plain(run, start_index=start_index)
