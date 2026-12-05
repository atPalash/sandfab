import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

from sandfab.pty_session import PtySession
from sandfab.tui import TerminalUI


class TerminalInteractionIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.session = PtySession(
            ["read answer", "printf 'received:%s\\n' \"$answer\""],
            self.root / "data",
            self.root / "control",
        )
        await self.session.start()

    async def asyncTearDown(self):
        self.session.kill()
        self.session.close()
        self.tmp.cleanup()

    def _attached_ui(self):
        ui = TerminalUI.__new__(TerminalUI)
        ui.mode = "attach"
        ui.attach_job = SimpleNamespace(pty=self.session)
        ui.prefix_pending = False
        ui.detached = False

        def detach():
            ui.detached = True
            ui.mode = "dash"

        ui._detach = detach
        return ui

    async def test_attached_input_reaches_job_and_ctrl_a_d_detaches(self):
        ui = self._attached_ui()

        ui._attach_input(b"answer from terminal\n")
        await asyncio.wait_for(self.session.wait(), timeout=10)
        await asyncio.sleep(0.1)

        output = (self.root / "control" / "console.log").read_text(
            encoding="utf-8"
        )
        self.assertIn("received:answer from terminal", output)

        ui._attach_input(b"\x01d")
        self.assertTrue(ui.detached)
        self.assertEqual(ui.mode, "dash")

    async def test_regular_q_is_forwarded_while_attached(self):
        ui = self._attached_ui()

        ui._attach_input(b"q\n")
        await asyncio.wait_for(self.session.wait(), timeout=10)
        await asyncio.sleep(0.1)

        output = (self.root / "control" / "console.log").read_text(encoding="utf-8")
        self.assertIn("received:q", output)
        self.assertFalse(ui.detached)

    def test_q_has_no_dashboard_action(self):
        ui = TerminalUI.__new__(TerminalUI)
        ui.finished = False
        ui.jobs = []
        ui.sel = 0
        ui.flash = ""
        ui._abort = Mock()
        ui.quit_event = Mock()
        ui.render = Mock()

        ui._dash_input(b"q")

        ui._abort.assert_not_called()
        ui.quit_event.set.assert_not_called()

    def test_job_attach_changes_tmux_prefix_for_ctrl_a_d(self):
        ui = TerminalUI.__new__(TerminalUI)
        ui.mode = "dash"
        ui.attach_job = None
        ui.attach_sub = None
        ui.out_task = None
        ui.prefix_pending = False
        ui._write = Mock()
        ui.render = Mock()
        ui._send_winsize = Mock()
        ui._drain = Mock()
        ui.fd = 0

        job = SimpleNamespace(
            pty=self.session,
            stage="build",
            name="job",
            status=SimpleNamespace(value="RUNNING"),
            log_path=self.root / "control" / "console.log",
        )
        job.log_path.parent.mkdir(parents=True, exist_ok=True)
        job.log_path.write_bytes(b"")

        with patch("sandfab.tui.tty.setraw"), \
                patch("sandfab.tui.asyncio.ensure_future"), \
                patch.object(ui, "_set_tmux_prefix") as set_prefix:
            ui._attach(job)
            set_prefix.assert_called_once_with("C-b", detach_key=False)

        with patch("sandfab.tui.tty.setcbreak"), \
                patch.object(ui, "_set_tmux_prefix") as set_prefix:
            ui._detach()
            set_prefix.assert_called_once_with("C-a", detach_key=True)


if __name__ == "__main__":
    unittest.main()
