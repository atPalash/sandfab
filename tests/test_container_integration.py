import json
import os
import subprocess
import time
import unittest
import uuid
from urllib.error import URLError
from urllib.request import Request, urlopen


@unittest.skipUnless(
    os.environ.get("SANDFAB_CONTAINER_TEST") == "1",
    "set SANDFAB_CONTAINER_TEST=1 to run container integration tests",
)
class ContainerIntegrationTest(unittest.TestCase):
    image = os.environ.get("SANDFAB_TEST_IMAGE", "sandfab:latest")

    def setUp(self):
        image_check = subprocess.run(
            ["podman", "image", "exists", self.image],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if image_check.returncode != 0:
            self.skipTest(f"container image not found: {self.image}")
        self.name = f"sandfab-test-{uuid.uuid4().hex[:12]}"
        subprocess.run(
            [
                "podman",
                "run",
                "-d",
                "--name",
                self.name,
                "-p",
                "127.0.0.1::8000",
                self.image,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        self.addCleanup(
            subprocess.run,
            ["podman", "rm", "-f", self.name],
            stdout=subprocess.DEVNULL,
            check=True,
        )
        address = subprocess.check_output(
            ["podman", "port", self.name, "8000/tcp"], text=True
        ).strip()
        self.api = f"http://{address}/api/pipelines"

        deadline = time.monotonic() + 15
        while True:
            try:
                self._request()
                break
            except (URLError, ConnectionError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)

    def _exec(self, *args, check=True):
        result = subprocess.run(
            ["podman", "exec", self.name, *args],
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

    def _request(self, path="", method="GET", body=None):
        request = Request(
            self.api + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    def test_dashboard_runs_pipeline_and_serves_result(self):
        self._request(
            method="POST",
            body={
                "name": "demo",
                "stages": ["build"],
                "jobs": [
                    {
                        "name": "job",
                        "stage": "build",
                        "script": ['echo container-ok > "$RESULT"'],
                    }
                ],
            },
        )
        self._request("/demo/run", "POST")
        deadline = time.monotonic() + 10
        status = self._request("/demo")["status"]
        while status == "RUNNING" and time.monotonic() < deadline:
            time.sleep(0.1)
            status = self._request("/demo")["status"]
        self.assertEqual(status, "SUCCESS")
        result = self._request("/demo/stages/build/jobs/job/result")
        self.assertEqual(result["content"].strip(), "container-ok")

    def test_setup_wizard_and_user_installed_cli_in_job(self):
        help_text = self._exec("bash", "-lc", "fuw.py --help").stdout
        for client in ("codex", "copilot", "claude", "kiro-cli", "gh", "glab"):
            self.assertIn(client, help_text)
        self.assertIn("{fetch,pr}", self._exec("bash", "-lc", "issue.py --help").stdout)
        self._exec(
            "sh",
            "-ec",
            """mkdir -p "$HOME/.local/bin"
printf '%s\n' '#!/bin/sh' 'echo local-codex' > "$HOME/.local/bin/codex"
chmod +x "$HOME/.local/bin/codex"
fuw.py --install codex""",
        )
        self.assertEqual(
            self._exec("bash", "-lc", "codex --version").stdout.strip(), "local-codex"
        )
        self._request(
            method="POST",
            body={
                "name": "tool",
                "stages": ["check"],
                "jobs": [
                    {"name": "version", "stage": "check", "script": ["codex --version"]}
                ],
            },
        )
        self._request("/tool/run", "POST")
        deadline = time.monotonic() + 10
        while (
            self._request("/tool")["status"] == "RUNNING"
            and time.monotonic() < deadline
        ):
            time.sleep(0.1)
        self.assertEqual(
            self._request("/tool/stages/check/jobs/version/result")["content"].strip(),
            "local-codex",
        )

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


if __name__ == "__main__":
    unittest.main()
