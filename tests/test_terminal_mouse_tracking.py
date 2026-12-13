"""Mouse-tracking contract tests for the three xterm surfaces in app.js.

Seam: the websocket-to-xterm write handlers in the served frontend
(``attachActiveShell``, ``mountLiveXterm``, ``mountHistoricalXterm``).
There is no browser harness in this repo, so, as in
``test_editor_rail_scroll.py``, the observable contract is which output
treatment each handler applies to PTY data before ``term.write``.

Settled behaviour (grill intent for issue #11):
- Interactive shells and live job terminals must pass mouse-tracking
  sequences through untouched, so an application that requests mouse
  tracking (e.g. Copilot interactive, including in the pipeline grill
  job) receives wheel/click events via xterm.js.
- Historical-log terminals keep stripping those sequences, so wheel
  events scroll the log view instead.
"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "sandfab/static/app.js").read_text()
CSS = (ROOT / "sandfab/static/styles.css").read_text()
WEB = (ROOT / "sandfab/web.py").read_text()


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
    def test_live_job_terminal_passes_mouse_tracking(self):
        # Pipeline jobs can be interactive (grill runs `copilot -i`), so
        # the live job terminal must not strip mouse modes either.
        seg = js_segment(
            "function mountLiveXterm(", "function mountHistoricalXterm("
        )
        self.assertNotIn("MOUSE_TRACKING_RE", seg)
        self.assertIn("term.write(ev.data)", seg)

    def test_historical_job_terminal_strips_mouse_tracking(self):
        seg = js_segment(
            "function mountHistoricalXterm(", "async function showJobResult()"
        )
        self.assertIn("MOUSE_TRACKING_RE", seg)
        self.assertIn("replace(MOUSE_TRACKING_RE", seg)


class StripScopeTest(unittest.TestCase):
    def test_stripping_is_applied_only_in_historical_terminals(self):
        # Exactly the historical-log site applies the strip; live
        # terminals (shells and jobs) must not.
        self.assertEqual(JS.count("replace(MOUSE_TRACKING_RE"), 1)

    def test_mouse_tracking_comment_records_live_passthrough(self):
        # The comment above the regex explains the historical-only
        # strip; it must also record that live terminals pass sequences
        # through, so the exception is not "fixed" back later.
        comment = JS[JS.index("// Strip mouse-tracking"):JS.index("const MOUSE_TRACKING_RE")]
        self.assertIn("historical", comment.lower())
        self.assertIn("live", comment.lower())


class AppControlHandoverTest(unittest.TestCase):
    def test_live_terminals_watch_buffer_changes(self):
        # Both live surfaces hand control to alternate-buffer apps
        # (VS Code behaviour); the historical terminal must not.
        live = js_segment("function mountLiveXterm(", "function mountHistoricalXterm(")
        shell = js_segment("function attachActiveShell()", "async function createShell()")
        historical = js_segment(
            "function mountHistoricalXterm(", "async function showJobResult()"
        )
        self.assertIn("watchTerminalAppControl(host, term)", live)
        self.assertIn("watchTerminalAppControl(host, term)", shell)
        self.assertNotIn("watchTerminalAppControl", historical)
        self.assertIn('term.buffer.active.type === "alternate"', JS)
        self.assertIn("term.buffer.onBufferChange", JS)

    def test_app_control_hides_viewport_scrollbar(self):
        self.assertIn(".xterm-app-control .xterm-viewport", CSS)
        self.assertIn("overflow-y: hidden", CSS)


class StaticRevalidationTest(unittest.TestCase):
    def test_static_assets_revalidate(self):
        self.assertIn('response.headers["Cache-Control"] = "no-cache"', WEB)
        self.assertIn('request.url.path.startswith("/static/")', WEB)


if __name__ == "__main__":
    unittest.main()
