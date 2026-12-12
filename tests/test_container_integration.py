import base64
import os
import pty
import select
import signal
import subprocess
import time
import unittest
import uuid


@unittest.skipUnless(
    os.environ.get("SANDFAB_CONTAINER_TEST") == "1",
    "set SANDFAB_CONTAINER_TEST=1 to run container integration tests",
)
class ContainerIntegrationTest(unittest.TestCase):
    image = os.environ.get("SANDFAB_TEST_IMAGE", "sandfab:latest")

    def setUp(self):
        image_check = subprocess.run(
            ["podman", "image", "exists", self.image],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if image_check.returncode != 0:
            self.skipTest(f"container image not found: {self.image}")
        tmux_check = subprocess.run(
            ["podman", "run", "--rm", self.image, "tmux", "-V"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if tmux_check.returncode != 0:
            self.skipTest(
                f"container image lacks tmux (build a current image): {self.image}"
            )

        self.name = f"sandfab-test-{uuid.uuid4().hex[:12]}"
        subprocess.run(
            ["podman", "run", "-d", "--name", self.name, self.image, "sleep", "infinity"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            ["podman", "exec", self.name, "mkdir", "-p", "/home/sandfab/work"],
            check=True,
            stdout=subprocess.DEVNULL,
        )

    def tearDown(self):
        subprocess.run(
            ["podman", "rm", "-f", self.name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _exec(self, *args, check=True):
        result = subprocess.run(
            ["podman", "exec", "-w", "/home/sandfab/work", self.name, *args],
            check=False,
            text=True,
            capture_output=True,
            timeout=30,
        )
        if check and result.returncode:
            self.fail(
                f"container command failed ({result.returncode}): "
                f"{result.stderr.strip()}"
            )
        return result

    def _write_pipeline(self, name, script):
        content = (
            f"name: {name}\n"
            "stages: [build]\n"
            "jobs:\n"
            "  - name: job\n"
            "    stage: build\n"
            "    script:\n"
            + "".join(f"      - {line!r}\n" for line in script)
        )
        encoded = base64.b64encode(content.encode()).decode()
        self._exec("sh", "-c", "mkdir -p definitions && "
                   f"printf '%s' {encoded} | base64 -d > definitions/{name}.yml")

    def _interactive_run_and_detach(self, pipeline):
        pid, fd = pty.fork()
        if pid == 0:
            os.execvp(
                "podman",
                [
                    "podman", "exec", "-it", "-w", "/home/sandfab/work",
                    self.name, "sandfab", pipeline, "run", "--yes",
                ],
            )

        output = bytearray()
        deadline = time.monotonic() + 30
        detached = False
        child_reaped = False
        try:
            while time.monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], 0.2)
                if ready:
                    try:
                        chunk = os.read(fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
                if b"RUNNING" in output and not detached:
                    os.write(fd, b"\x01d")
                    detached = True
            if not detached:
                self.fail(f"interactive run never reached RUNNING:\n{output!r}")

            _, status = os.waitpid(pid, 0)
            child_reaped = True
            self.assertEqual(os.waitstatus_to_exitcode(status), 0, output)
        finally:
            if not child_reaped and not self._process_exited(pid):
                os.kill(pid, signal.SIGTERM)
                os.waitpid(pid, 0)
            os.close(fd)

    @staticmethod
    def _process_exited(pid):
        result = os.waitpid(pid, os.WNOHANG)
        return result[0] == pid

    def test_pipeline_commands_and_interactive_detach(self):
        # User tools are installed by fuw.py at first use, not baked into
        # the image: a fresh image has none of them.
        absent = self._exec(
            "sh", "-c",
            "for tool in copilot claude kiro-cli gh glab; do "
            "! command -v \"$tool\" >/dev/null 2>&1 || exit 1; "
            "done && "
            "test ! -e \"$HOME/.copilot/caveman\" && "
            "test ! -e \"$HOME/.kiro/skills/caveman\" && "
            "test ! -e \"$HOME/.claude/skills/caveman\" && "
            "test ! -e \"$HOME/.claude/plugins/cache/caveman\" && "
            "command -v node >/dev/null 2>&1 && "
            "test -z \"$(git config --system --get-all "
            "credential.helper 2>/dev/null)\" && "
            "test -z \"$(git config --system --get-all "
            "credential.https://github.com.helper 2>/dev/null)\" && "
            "echo absent",
        )
        self.assertIn("absent", absent.stdout)

        self._write_pipeline("demo", ["echo container-ok"])

        listed = self._exec("sandfab", "list")
        self.assertIn("demo", listed.stdout)

        completed = self._exec("sandfab", "demo", "run", "--yes")
        self.assertIn("demo: SUCCESS", completed.stdout)

        status = self._exec("sandfab", "demo", "status")
        self.assertIn("demo\tSUCCESS", status.stdout)
        self.assertIn("  build\tSUCCESS", status.stdout)
        self.assertIn("    job\tSUCCESS", status.stdout)

        self._write_pipeline("interactive", ["sleep 5", "echo detached-ok"])
        self._interactive_run_and_detach("interactive")
        time.sleep(1)
        detached_status = self._exec("sandfab", "interactive", "status")
        self.assertIn("interactive\tRUNNING", detached_status.stdout)
        self.assertIn("  build\tRUNNING", detached_status.stdout)
        self.assertIn("    job\tRUNNING", detached_status.stdout)
        cancelled = self._exec("sandfab", "interactive", "cancel")
        self.assertIn("interactive: CANCELLED", cancelled.stdout)
        cancelled_status = self._exec("sandfab", "interactive", "status")
        self.assertIn("interactive\tCANCELLED", cancelled_status.stdout)
        self.assertIn("  build\tRUNNING", cancelled_status.stdout)
        self.assertIn("    job\tRUNNING", cancelled_status.stdout)

    def test_git_completion_registered_in_login_shell(self):
        result = self._exec("bash", "-l", "-c", "complete -p git")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-F", result.stdout)
        self.assertTrue(result.stdout.rstrip().endswith("git"), result.stdout)

    def test_login_shell_silent_without_git_completion_file(self):
        path = "/usr/share/bash-completion/completions/git"
        hidden = path + ".sandfab-test-hidden"
        self._exec("sudo", "-n", "mv", path, hidden)
        try:
            result = self._exec("bash", "-l", "-c", "echo login-ok")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "login-ok")
            self.assertEqual(result.stderr, "")
        finally:
            self._exec("sudo", "-n", "mv", hidden, path)

    def test_similar_pipeline_names_do_not_collide(self):
        self._write_pipeline("demo-ai", ["sleep 5", "echo ai"])
        self._write_pipeline("demo", ["sleep 5", "echo demo"])

        self._interactive_run_and_detach("demo-ai")
        self._interactive_run_and_detach("demo")

        ai_status = self._exec("sandfab", "demo-ai", "status")
        demo_status = self._exec("sandfab", "demo", "status")
        self.assertIn("demo-ai\tRUNNING", ai_status.stdout)
        self.assertIn("demo\tRUNNING", demo_status.stdout)

        self._exec("sandfab", "demo-ai", "cancel")
        self._exec("sandfab", "demo", "cancel")
        ai_cancelled = self._exec("sandfab", "demo-ai", "status")
        demo_cancelled = self._exec("sandfab", "demo", "status")
        self.assertIn("demo-ai\tCANCELLED", ai_cancelled.stdout)
        self.assertIn("demo\tCANCELLED", demo_cancelled.stdout)


if __name__ == "__main__":
    unittest.main()
