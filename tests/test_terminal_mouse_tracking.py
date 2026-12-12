"""Mouse-tracking contract tests for the three xterm surfaces in app.js.

Seam: the websocket-to-xterm write handlers in the served frontend
(``attachActiveShell``, ``mountLiveXterm``, ``mountHistoricalXterm``).
There is no browser harness in this repo, so, as in
``test_editor_rail_scroll.py``, the observable contract is which output
treatment each handler applies to PTY data before ``term.write``.

Settled behaviour (grill intent for issue #11):
- Interactive shells must pass mouse-tracking sequences through
  untouched, so an application that requests mouse tracking (e.g.
  Copilot interactive) receives wheel/click events via xterm.js.
- Pipeline job live and historical-log terminals keep stripping those
  sequences, so wheel events scroll the log view instead.
"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "sandfab/static/app.js").read_text()


def js_segment(start_marker, end_marker):
    start = JS.index(start_marker)
    end = JS.index(end_marker, start)
    return JS[start:end]


class InteractiveShellPassthroughTest(unittest.TestCase):
    def test_interactive_shell_does_not_strip_mouse_tracking(self):
        seg = js_segment("function attachActiveShell()", "async function createShell()")
        self.assertNotIn("MOUSE_TRACKING_RE", seg)

    def test_interactive_shell_writes_pty_output_unchanged(self):
        seg = js_segment("function attachActiveShell()", "async function createShell()")
        self.assertIn("term.write(ev.data)", seg)


class JobTerminalStripTest(unittest.TestCase):
    def test_live_job_terminal_strips_mouse_tracking(self):
        seg = js_segment(
            "function mountLiveXterm(", "function mountHistoricalXterm("
        )
        self.assertIn("MOUSE_TRACKING_RE", seg)
        self.assertIn("replace(MOUSE_TRACKING_RE", seg)

    def test_historical_job_terminal_strips_mouse_tracking(self):
        seg = js_segment(
            "function mountHistoricalXterm(", "async function showJobResult()"
        )
        self.assertIn("MOUSE_TRACKING_RE", seg)
        self.assertIn("replace(MOUSE_TRACKING_RE", seg)


class StripScopeTest(unittest.TestCase):
    def test_stripping_is_applied_only_in_job_terminals(self):
        # Exactly the two job-terminal sites apply the strip; the
        # interactive-shell handler must not.
        self.assertEqual(JS.count("replace(MOUSE_TRACKING_RE"), 2)

    def test_mouse_tracking_comment_records_interactive_exception(self):
        # The comment above the regex explains the job-terminal strip;
        # it must also record that interactive shells pass sequences
        # through, so the exception is not "fixed" back later.
        comment = JS[JS.index("// Strip mouse-tracking"):JS.index("const MOUSE_TRACKING_RE")]
        self.assertIn("interactive shell", comment.lower())


if __name__ == "__main__":
    unittest.main()
