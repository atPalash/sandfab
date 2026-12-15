"""Browser behavior against a real dashboard and an isolated work directory."""

import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.request import urlopen


@unittest.skipUnless(
    os.getenv("SANDFAB_BROWSER_TEST") == "1", "requires Playwright Chromium"
)
class DashboardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright

        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "sandfab.web.app:create_app",
                    "--factory",
                    "--fd",
                    str(sock.fileno()),
                    "--loop",
                    "asyncio",
                    "--log-level",
                    "error",
                ],
                cwd=Path(__file__).resolve().parents[1],
                pass_fds=(sock.fileno(),),
                env={**os.environ, "SANDFAB_WORK_ROOT": tmp.name},
            )
        cls.addClassCleanup(process.wait, 10)
        cls.addClassCleanup(process.terminate)
        deadline = time.monotonic() + 10
        while True:
            try:
                with urlopen(cls.url, timeout=1):
                    break
            except OSError:
                if process.poll() is not None or time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 700})
        self.addCleanup(self.page.close)
        self.page.set_default_timeout(6000)
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        # Observe xterm's public modes without reaching into dashboard state.
        self.page.add_init_script("""Object.defineProperty(window, 'Terminal', {
          configurable: true, set(T) {
            Object.defineProperty(window, 'Terminal', {value: class extends T {
              constructor(options) {super(options); window.lastTerm = this;}
            }});
          }
        });""")

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def create(self, name, script):
        response = self.page.request.post(
            self.url + "/api/pipelines",
            data={
                "name": name,
                "stages": ["build"],
                "jobs": [{"stage": "build", "name": "job", "script": [script]}],
            },
        )
        self.assertEqual(response.status, 201)

    def test_filter_keeps_attached_live_terminal(self):
        self.create("interactive", "echo ready; read -r reply; echo $reply")
        p = self.page
        p.goto(self.url + "/pipelines")
        p.click('[data-action="run"][data-name="interactive"]')
        p.click('[data-select-pipe="interactive"]')
        p.wait_for_selector(".xterm")
        p.evaluate("window.attached=document.querySelector('.xterm')")
        p.click('[data-toggle-menu="interactive"]')
        p.click('[data-toggle-menu="interactive"]')
        p.click('[data-filter="idle"]')
        p.wait_for_selector('[data-select-pipe="interactive"]', state="detached")
        self.assertTrue(p.evaluate("window.attached.isConnected"))
        p.locator(".xterm-helper-textarea").focus()
        p.keyboard.type("done")
        p.keyboard.press("Enter")
        self.wait_success("interactive")

    def wait_success(self, name):
        self.page.wait_for_function(
            "async name => (await (await fetch('/api/pipelines/'+name)).json()).status==='SUCCESS'",
            arg=name,
        )

    def test_editor_yaml_save_run_and_read_result(self):
        p = self.page
        p.goto(self.url + "/pipelines")
        p.click("#btn-create")
        p.fill("#ed-pipe-name", "browsercheck")
        p.fill("#ed-job-script", "echo browser-ok")
        p.click("#ed-show-yaml")
        p.wait_for_function(
            'document.querySelector("#ed-yaml-text").value.includes("browser-ok")'
        )
        self.assertNotIn("railScrollTop", p.input_value("#ed-yaml-text"))
        p.click("#ed-yaml-apply")
        p.click("#ed-save")
        p.click('[data-action="run"][data-name="browsercheck"]')
        self.wait_success("browsercheck")
        p.click('[data-select-pipe="browsercheck"]')
        p.wait_for_selector(".xterm")
        p.click("#btn-term-view")
        p.get_by_text("browser-ok", exact=False).first.wait_for()

    def test_stage_rail_reveals_changes_and_keeps_scroll_position(self):
        p = self.page
        p.goto(self.url + "/pipelines/new")
        rail = p.locator(".ed-rail-list")

        def visible():
            p.wait_for_function("""() => {
                const rail=document.querySelector('.ed-rail-list').getBoundingClientRect();
                const job=document.querySelector('.ed-job-sel').getBoundingClientRect();
                return job.top >= rail.top-1 && job.bottom <= rail.bottom+1;
            }""")

        for i in range(1, 10):
            p.once("dialog", lambda d: d.accept(d.default_value))
            p.click("#ed-add-stage")
        visible()
        self.assertGreater(rail.evaluate("r=>r.scrollTop"), 0)
        self.assertEqual(p.evaluate("window.scrollY"), 0)
        self.assertEqual(rail.evaluate("r=>getComputedStyle(r).overflowY"), "auto")
        self.assertEqual(
            p.locator(".ed-rail").evaluate("r=>getComputedStyle(r).position"), "sticky"
        )
        p.click('[data-add-job="9"]')
        visible()
        p.click('[data-stage-up="9"]')
        visible()
        pos = rail.evaluate("r=>r.scrollTop")
        p.click('[data-select-job="8:0"]')
        p.click("#ed-apply-job")
        self.assertEqual(rail.evaluate("r=>r.scrollTop"), pos)
        p.click('[data-stage-menu="8"]')
        menu = p.locator(".ed-rail .menu-pop")
        self.assertEqual(menu.evaluate("m=>getComputedStyle(m).position"), "fixed")
        box = menu.bounding_box()
        self.assertLessEqual(box["y"] + box["height"], 700)
        p.click('[data-stage-menu="8"]')
        p.select_option("#ed-job-stage", "0")
        p.click("#ed-apply-job")
        visible()
        self.assertEqual(
            p.locator(".ed-job-sel").get_attribute("data-select-job"), "0:1"
        )
        p.set_viewport_size({"width": 600, "height": 700})
        self.assertEqual(rail.evaluate("r=>getComputedStyle(r).overflowY"), "visible")
        self.assertEqual(
            p.locator(".ed-rail").evaluate("r=>getComputedStyle(r).position"), "static"
        )

    def assert_live_mouse(self):
        self.page.wait_for_function(
            'window.lastTerm?.modes.mouseTrackingMode === "vt200"'
        )
        viewport = self.page.locator(".xterm-app-control .xterm-viewport")
        self.assertEqual(
            viewport.evaluate("v=>getComputedStyle(v).overflowY"), "hidden"
        )

    def test_live_and_historical_job_mouse_modes(self):
        p = self.page
        self.create(
            "mouse", r"printf '\033[?1049h\033[?1000;1006hREADY'; read -r reply"
        )
        p.goto(self.url + "/pipelines")
        p.click('[data-action="run"][data-name="mouse"]')
        p.click('[data-select-pipe="mouse"]')
        self.assert_live_mouse()
        p.locator(".xterm-helper-textarea").focus()
        p.keyboard.press("Enter")
        self.wait_success("mouse")
        p.reload()
        p.click('[data-select-pipe="mouse"]')
        p.wait_for_function('window.lastTerm?.buffer.active.type==="alternate"')
        self.assertEqual(p.evaluate("lastTerm.modes.mouseTrackingMode"), "none")
        self.assertEqual(p.locator(".xterm-app-control").count(), 0)

    def test_shell_mouse_modes_and_restore(self):
        p = self.page
        p.goto(self.url + "/terminals")
        p.wait_for_function("window.lastTerm?.buffer.active.length > 0")
        p.locator(".xterm-helper-textarea").focus()
        p.keyboard.type(r"printf '\033[?1049h\033[?1000h'")
        p.keyboard.press("Enter")
        self.assert_live_mouse()
        p.keyboard.type(r"printf '\033[?1000l\033[?1049l'")
        p.keyboard.press("Enter")
        p.wait_for_function('lastTerm.buffer.active.type==="normal"')
        self.assertEqual(p.locator(".xterm-app-control").count(), 0)
