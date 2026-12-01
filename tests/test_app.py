import base64
import importlib
import os
import tempfile
import time
import unittest

from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from sandfab import app as app_module
from sandfab import config, registry, runner
from sandfab.models import JobDef, PipelineDef
from sandfab.runner import build_run
from sandfab.states import JobStatus, PipelineStatus


def _definition(name="demo", script=None):
    return PipelineDef(
        name=name,
        stages=["build"],
        jobs=[JobDef(name="j", stage="build", script=script or ["true"])],
    )


def _wait(cond, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError("condition not met within timeout")


class _AppTestBase(unittest.TestCase):
    def setUp(self):
        self._prev_env = os.environ.get("SANDFAB_WORK_ROOT")
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["SANDFAB_WORK_ROOT"] = self._tmp.name
        importlib.reload(config)
        registry.definitions.clear()
        registry.runs.clear()

    def tearDown(self):
        for run in list(registry.runs.values()):
            for stage in getattr(run, "stages", []):
                for job in stage.jobs:
                    if job.pty is not None:
                        try:
                            job.pty.kill()
                        except Exception:
                            pass
                        job.pty.close()
        registry.definitions.clear()
        registry.runs.clear()
        if self._prev_env is None:
            os.environ.pop("SANDFAB_WORK_ROOT", None)
        else:
            os.environ["SANDFAB_WORK_ROOT"] = self._prev_env
        importlib.reload(config)
        self._tmp.cleanup()


class RunDecisionTest(_AppTestBase):
    def test_already_running_returns_409(self):
        with TestClient(app_module.app) as client:
            registry.register_definition(_definition("p"))
            run = build_run(registry.definitions["p"])
            run.status = PipelineStatus.RUNNING
            registry.runs["p"] = run

            resp = client.post("/api/pipelines/p/run")
            self.assertEqual(resp.status_code, 409)
            self.assertIn("already running", resp.json()["error"])
            self.assertIs(registry.runs["p"], run)

    def test_finished_without_confirm_warns(self):
        with TestClient(app_module.app) as client:
            registry.register_definition(_definition("p"))
            run = build_run(registry.definitions["p"])
            run.status = PipelineStatus.SUCCESS
            registry.runs["p"] = run

            resp = client.post("/api/pipelines/p/run")
            self.assertEqual(resp.status_code, 409)
            body = resp.json()
            self.assertIn("warning", body)
            self.assertIn("p", body["warning"])
            # Nothing was cleared or started.
            self.assertIs(registry.runs["p"], run)

    def test_confirm_clears_and_starts_fresh_run(self):
        with TestClient(app_module.app) as client:
            registry.register_definition(_definition("p", script=["true"]))
            old = build_run(registry.definitions["p"])
            old.status = PipelineStatus.SUCCESS
            registry.runs["p"] = old

            resp = client.post("/api/pipelines/p/run?confirm=true")
            self.assertEqual(resp.status_code, 200)
            new = registry.runs["p"]
            self.assertIsNot(new, old)
            self.assertIsInstance(new, runner.RunState)
            self.assertIn(
                new.status,
                (PipelineStatus.RUNNING, PipelineStatus.SUCCESS),
            )

    def test_unknown_pipeline_returns_404(self):
        with TestClient(app_module.app) as client:
            resp = client.post("/api/pipelines/missing/run")
            self.assertEqual(resp.status_code, 404)


class ResumeDecisionTest(_AppTestBase):
    def test_resume_non_timedout_returns_409(self):
        with TestClient(app_module.app) as client:
            registry.register_definition(_definition("p"))
            run = build_run(registry.definitions["p"])
            run.status = PipelineStatus.SUCCESS
            registry.runs["p"] = run

            resp = client.post("/api/pipelines/p/resume")
            self.assertEqual(resp.status_code, 409)


class ReloadDefinitionsTest(_AppTestBase):
    def test_reload_reports_bad_file(self):
        defs_dir = config.DEFINITIONS_ROOT
        defs_dir.mkdir(parents=True, exist_ok=True)
        (defs_dir / "good.yml").write_text(
            "name: goodpipe\n"
            "stages: [build]\n"
            "jobs:\n"
            "  - name: j\n"
            "    stage: build\n"
            "    script: [echo hi]\n",
            encoding="utf-8",
        )
        (defs_dir / "bad.yml").write_text(
            "name: bad name!\n"
            "stages: [build]\n"
            "jobs:\n"
            "  - name: j\n"
            "    stage: build\n"
            "    script: [echo hi]\n",
            encoding="utf-8",
        )

        with TestClient(app_module.app) as client:
            resp = client.post("/api/definitions/reload")
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["loaded"], ["goodpipe"])
            self.assertEqual(len(body["errors"]), 1)
            self.assertEqual(body["errors"][0]["file"], "bad.yml")
            self.assertIn("goodpipe", registry.definitions)
            self.assertNotIn("bad name!", registry.definitions)


class WebSocketBranchTest(_AppTestBase):
    def test_unknown_job_closes_4404(self):
        with TestClient(app_module.app) as client:
            with client.websocket_connect("/ws/jobs/none/build/j") as ws:
                frame = ws.receive_json()
                self.assertEqual(frame["type"], "error")
                self.assertEqual(frame["code"], "no_job")
                with self.assertRaises(WebSocketDisconnect) as ctx:
                    ws.receive_json()
                self.assertEqual(ctx.exception.code, 4404)

    def test_skipped_job_no_output_closes_4405(self):
        with TestClient(app_module.app) as client:
            run = build_run(_definition("p"))
            job = run.stages[0].jobs[0]
            job.status = JobStatus.SKIPPED  # pty stays None, no console.log
            registry.runs["p"] = run

            with client.websocket_connect("/ws/jobs/p/build/j") as ws:
                frame = ws.receive_json()
                self.assertEqual(frame["type"], "info")
                self.assertEqual(frame["code"], "no_output")
                with self.assertRaises(WebSocketDisconnect) as ctx:
                    ws.receive_json()
                self.assertEqual(ctx.exception.code, 4405)

    def test_finished_job_replays_and_ignores_input(self):
        with TestClient(app_module.app) as client:
            run = build_run(_definition("p"))
            job = run.stages[0].jobs[0]
            job.log_path.parent.mkdir(parents=True, exist_ok=True)
            job.log_path.write_bytes(b"DONE OUTPUT\n")

            class _FinishedPty:
                def __init__(self):
                    self.written = []

                def write(self, data):
                    self.written.append(data)

                def close(self):
                    pass

                def kill(self):
                    pass

            fake = _FinishedPty()
            job.pty = fake
            job.status = JobStatus.SUCCESS
            registry.runs["p"] = run

            with client.websocket_connect("/ws/jobs/p/build/j") as ws:
                frame = ws.receive_json()
                self.assertEqual(frame["type"], "data")
                self.assertEqual(
                    base64.b64decode(frame["data"]), b"DONE OUTPUT\n"
                )
                # Inbound is ignored on a finished (read-only) job.
                ws.send_json(
                    {"type": "input", "data": base64.b64encode(b"x").decode()}
                )
                time.sleep(0.2)
            self.assertEqual(fake.written, [])

    def test_running_job_atomic_replay_then_live(self):
        script = ["printf 'REPLAY\\n'", "read x", "printf 'LIVE:%s\\n' \"$x\""]
        with TestClient(app_module.app) as client:
            registry.register_definition(_definition("p", script=script))
            resp = client.post("/api/pipelines/p/run")
            self.assertEqual(resp.status_code, 200)

            run = registry.runs["p"]
            job = run.stages[0].jobs[0]
            _wait(
                lambda: job.pty is not None
                and job.log_path.exists()
                and b"REPLAY" in job.log_path.read_bytes()
            )

            with client.websocket_connect("/ws/jobs/p/build/j") as ws:
                first = ws.receive_json()
                self.assertEqual(first["type"], "data")
                replay = base64.b64decode(first["data"])
                self.assertIn(b"REPLAY", replay)
                self.assertNotIn(b"LIVE", replay)

                ws.send_json(
                    {
                        "type": "input",
                        "data": base64.b64encode(b"go\n").decode(),
                    }
                )
                live = b""
                for _ in range(100):
                    msg = ws.receive_json()
                    if msg["type"] == "data":
                        live += base64.b64decode(msg["data"])
                        if b"LIVE:go" in live:
                            break
                self.assertIn(b"LIVE:go", live)


if __name__ == "__main__":
    unittest.main()
