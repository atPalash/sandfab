"""Tests for the Sandfab web dashboard API, WebSocket terminal, and SSE stream."""

import importlib
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from sandfab import config


def _sample_pipeline(name: str = "api-service", script: list[str] | None = None) -> dict:
    return {
        "name": name,
        "stages": ["build", "test"],
        "jobs": [
            {
                "name": "compile",
                "stage": "build",
                "script": script or ["echo built > out.txt", "echo build-ok"],
            },
            {
                "name": "unit",
                "stage": "test",
                "script": ['cat "$INPUT_FILE"', "echo test-ok"],
            },
        ],
        "secrets": ["API_TOKEN"],
    }


def _poll_until(predicate, timeout: float = 10.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    raise AssertionError("condition not met within timeout")


class WebApiTest(unittest.TestCase):
    def setUp(self):
        self._prev_env = os.environ.get("SANDFAB_WORK_ROOT")
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["SANDFAB_WORK_ROOT"] = self._tmp.name
        importlib.reload(config)
        from sandfab.web.app import create_app
        self.app = create_app()
        self.client_cm = TestClient(self.app)
        self.client = self.client_cm.__enter__()

    def tearDown(self):
        self.client_cm.__exit__(None, None, None)
        if self._prev_env is None:
            os.environ.pop("SANDFAB_WORK_ROOT", None)
        else:
            os.environ["SANDFAB_WORK_ROOT"] = self._prev_env
        importlib.reload(config)
        self._tmp.cleanup()

    # -- UI routes ---------------------------------------------------------

    def test_spa_routes_serve_html(self):
        for path in ("/", "/pipelines", "/pipelines/api-service/edit", "/terminals", "/analytics"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertIn("text/html", resp.headers["content-type"])

    # -- #1 & #2: List & Create --------------------------------------------

    def test_static_assets_revalidate(self):
        for asset in ("app.js", "editor.js", "terminals.js", "styles.css"):
            response = self.client.get("/static/" + asset)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-cache")
            cached = self.client.get(
                "/static/" + asset, headers={"If-None-Match": response.headers["etag"]}
            )
            self.assertEqual(cached.status_code, 304)

    def test_start_storage_error_is_reported_and_retryable(self):
        self.client.post("/api/pipelines", json=_sample_pipeline("retryable"))
        url = "/api/pipelines/retryable/run"
        with patch("sandfab.storage.runs.save", side_effect=OSError("disk full")):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 503)
        self.assertIn("storage", response.json()["detail"])
        self.assertEqual(self.client.post(url).status_code, 200)
        _poll_until(
            lambda: (
                self.client.get("/api/pipelines/retryable").json()["status"]
                == "SUCCESS"
            )
        )

    def test_list_empty_ignores_bundled_examples(self):
        resp = self.client.get("/api/pipelines")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["pipelines"], [])
        self.assertEqual(body["kpis"]["total"], 0)

    def test_create_list_filter_and_sort(self):
        r1 = self.client.post("/api/pipelines", json=_sample_pipeline("beta-svc"))
        self.assertEqual(r1.status_code, 201)
        self.assertTrue((config.DEFINITIONS_ROOT / "beta-svc.yml").is_file())

        r2 = self.client.post("/api/pipelines", json=_sample_pipeline("alpha-svc"))
        self.assertEqual(r2.status_code, 201)

        # Duplicate create rejected with 409.
        r_dup = self.client.post("/api/pipelines", json=_sample_pipeline("alpha-svc"))
        self.assertEqual(r_dup.status_code, 409)

        # Default sort: name asc.
        listing = self.client.get("/api/pipelines?sort=name&order=asc").json()
        self.assertEqual([p["name"] for p in listing["pipelines"]], ["alpha-svc", "beta-svc"])
        self.assertEqual(listing["kpis"]["total"], 2)
        self.assertEqual(listing["kpis"]["idle"], 2)
        self.assertEqual(listing["pipelines"][0]["status"], "IDLE")

        # Descending sort.
        desc = self.client.get("/api/pipelines?sort=name&order=desc").json()
        self.assertEqual([p["name"] for p in desc["pipelines"]], ["beta-svc", "alpha-svc"])

        # Search query ?q=.
        searched = self.client.get("/api/pipelines?q=alpha").json()
        self.assertEqual([p["name"] for p in searched["pipelines"]], ["alpha-svc"])

        # Status filter ?status=.
        running_only = self.client.get("/api/pipelines?status=running").json()
        self.assertEqual(running_only["pipelines"], [])
        idle_only = self.client.get("/api/pipelines?status=idle").json()
        self.assertEqual(len(idle_only["pipelines"]), 2)

    def test_create_validates_names_and_stage_job_limits(self):
        # Unsafe name.
        bad_name = _sample_pipeline("../escape")
        self.assertEqual(self.client.post("/api/pipelines", json=bad_name).status_code, 422)

        # Too many jobs (>5) in a single stage.
        too_many = {
            "name": "overloaded",
            "stages": ["build"],
            "jobs": [
                {"name": f"j{i}", "stage": "build", "script": ["true"]}
                for i in range(6)
            ],
            "secrets": [],
        }
        self.assertEqual(self.client.post("/api/pipelines", json=too_many).status_code, 422)

        # Empty stage (0 jobs).
        empty_stage = {
            "name": "empty-stage",
            "stages": ["build", "test"],
            "jobs": [{"name": "j1", "stage": "build", "script": ["true"]}],
            "secrets": [],
        }
        self.assertEqual(self.client.post("/api/pipelines", json=empty_stage).status_code, 422)

    # -- pipeline.yml YAML modal: validate ---------------------------------

    def test_yaml_validate_returns_normalized_definition(self):
        text = (
            "name: pasted-pipe\n"
            "stages: [build, test]\n"
            "jobs:\n"
            "  - name: compile\n"
            "    stage: build\n"
            "    script: |\n"
            "      echo built\n"
            "  - name: unit\n"
            "    stage: test\n"
            "    script: [echo tested]\n"
            "    inputs: [build/compile]\n"
            "secrets: [API_TOKEN]\n"
            "timeout: 90\n"
        )
        resp = self.client.post("/api/pipeline-yaml/validate", json={"yaml": text})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["name"], "pasted-pipe")
        self.assertEqual(body["stages"], ["build", "test"])
        self.assertEqual(body["jobs"][0]["script"], ["echo built\n"])
        self.assertIsNone(body["jobs"][0]["inputs"])
        self.assertEqual(body["jobs"][1]["inputs"], ["build/compile"])
        self.assertEqual(body["secrets"], ["API_TOKEN"])
        self.assertEqual(body["timeout"], 90)
        self.assertIsNone(body["schedule"])
        # Validate persists nothing.
        self.assertEqual(self.client.get("/api/pipelines").json()["pipelines"], [])

    def test_yaml_validate_rejects_six_jobs_in_stage(self):
        jobs = "\n".join(
            f"  - name: j{i}\n    stage: build\n    script: ['true']" for i in range(6)
        )
        text = f"name: overloaded\nstages: [build]\njobs:\n{jobs}\n"
        resp = self.client.post("/api/pipeline-yaml/validate", json={"yaml": text})
        self.assertEqual(resp.status_code, 422, resp.text)
        self.assertIn("stage 'build' has 6 jobs", resp.json()["detail"])
        self.assertEqual(self.client.get("/api/pipelines").json()["pipelines"], [])

    def test_yaml_validate_rejects_invalid_definitions(self):
        valid_job = "  - name: j1\n    stage: build\n    script: ['true']\n"
        cases = {
            "blank": ("", "must be a mapping"),
            "non-mapping": ("- just\n- a\n- list\n", "must be a mapping"),
            "syntax": ("name: [unclosed\n", "invalid YAML"),
            "duplicate key": (
                "name: dup\nname: dup2\nstages: [build]\njobs:\n" + valid_job,
                "duplicate key 'name'",
            ),
            "unknown job key": (
                "name: badjob\nstages: [build]\njobs:\n"
                "  - name: j1\n    stage: build\n    script: ['true']\n    output: x.txt\n",
                "invalid pipeline definition",
            ),
            "duplicate stage": (
                "name: dupstage\nstages: [build, build]\njobs:\n" + valid_job,
                "duplicate stage 'build'",
            ),
            "later-stage input": (
                "name: later\nstages: [build, test]\njobs:\n"
                "  - name: j1\n    stage: build\n    script: ['true']\n"
                "    inputs: [test/j2]\n"
                "  - name: j2\n    stage: test\n    script: ['true']\n",
                "must come from an earlier stage",
            ),
            "unknown input job": (
                "name: unknownin\nstages: [build, test]\njobs:\n"
                "  - name: j1\n    stage: build\n    script: ['true']\n"
                "  - name: j2\n    stage: test\n    script: ['true']\n"
                "    inputs: [build/nope]\n",
                "references unknown job",
            ),
            "bad cron": (
                "name: badcron\nstages: [build]\njobs:\n" + valid_job
                + "schedule: {cron: 'not cron', enabled: true}\n",
                "invalid schedule cron",
            ),
            "empty script": (
                "name: emptyscript\nstages: [build]\njobs:\n"
                "  - name: j1\n    stage: build\n    script: []\n",
                "script must not be empty",
            ),
            "blank name": (
                "name: ''\nstages: [build]\njobs:\n" + valid_job,
                "invalid pipeline name ''",
            ),
            "invalid secret name": (
                "name: badsecret\nstages: [build]\njobs:\n" + valid_job
                + "secrets: ['1BAD']\n",
                "invalid secret name '1BAD'",
            ),
            "timeout below one second": (
                "name: badtimeout\nstages: [build]\njobs:\n" + valid_job
                + "timeout: 0\n",
                "timeout must be at least 1 second",
            ),
            "blank script lines": (
                "name: blankscript\nstages: [build]\njobs:\n"
                "  - name: j1\n    stage: build\n    script: ['   ']\n",
                "script is blank",
            ),
        }
        for label, (text, needle) in cases.items():
            with self.subTest(label=label):
                resp = self.client.post(
                    "/api/pipeline-yaml/validate", json={"yaml": text}
                )
                self.assertEqual(resp.status_code, 422, resp.text)
                detail = resp.json()["detail"]
                self.assertIsInstance(detail, str)
                self.assertIn(needle, detail)
        self.assertEqual(self.client.get("/api/pipelines").json()["pipelines"], [])

    def test_yaml_validate_absent_optionals_are_null_or_empty(self):
        text = (
            "name: bare\nstages: [build]\njobs:\n"
            "  - name: j1\n    stage: build\n    script: ['true']\n"
        )
        resp = self.client.post("/api/pipeline-yaml/validate", json={"yaml": text})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertIsNone(body["jobs"][0]["inputs"])
        self.assertEqual(body["secrets"], [])
        self.assertIsNone(body["timeout"])
        self.assertIsNone(body["schedule"])

    def test_yaml_validate_ignores_unknown_top_level_keys(self):
        # Loader parity (Q14): unknown top-level keys ignored in v1.
        text = (
            "name: stray\nstages: [build]\noutputs: [x.txt]\njobs:\n"
            "  - name: j1\n    stage: build\n    script: ['true']\n"
        )
        resp = self.client.post("/api/pipeline-yaml/validate", json={"yaml": text})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["name"], "stray")

    def test_yaml_generate_returns_canonical_yaml_and_persists_nothing(self):
        import yaml as _yaml

        payload = {
            "name": "gen-pipe",
            "stages": ["build", "test"],
            "jobs": [
                {"name": "compile", "stage": "build", "script": ["echo a: b", "echo 'q'"]},
                {"name": "unit", "stage": "test", "script": ["echo tested"], "inputs": []},
            ],
            "secrets": ["API_TOKEN"],
            "timeout": 120,
            "schedule": {"cron": "30 8 * * *", "enabled": True},
        }
        resp = self.client.post("/api/pipeline-yaml/generate", json=payload)
        self.assertEqual(resp.status_code, 200, resp.text)
        text = resp.json()["yaml"]
        parsed = _yaml.safe_load(text)
        self.assertEqual(
            list(parsed.keys()),
            ["name", "stages", "jobs", "secrets", "timeout", "schedule"],
        )
        self.assertEqual(parsed["name"], "gen-pipe")
        self.assertEqual(
            parsed["jobs"][0],
            {"name": "compile", "stage": "build", "script": ["echo a: b", "echo 'q'"]},
        )
        # inputs: [] kept, inputs: null omitted by canonical dump.
        self.assertEqual(parsed["jobs"][1]["inputs"], [])
        self.assertEqual(parsed["secrets"], ["API_TOKEN"])
        self.assertEqual(parsed["timeout"], 120)
        self.assertEqual(parsed["schedule"], {"cron": "30 8 * * *", "enabled": True})
        # Generated YAML must itself validate.
        checked = self.client.post("/api/pipeline-yaml/validate", json={"yaml": text})
        self.assertEqual(checked.status_code, 200, checked.text)
        # Persists nothing.
        self.assertEqual(self.client.get("/api/pipelines").json()["pipelines"], [])
        self.assertFalse((config.DEFINITIONS_ROOT / "gen-pipe.yml").exists())

    def test_yaml_generate_omits_unset_optionals_and_renders_blank_name(self):
        import yaml as _yaml

        # Create-view default state (Q13): blank name still renders as YAML.
        payload = {
            "name": "",
            "stages": ["build"],
            "jobs": [
                {"name": "compile", "stage": "build", "script": ['echo "hello from sandfab"']}
            ],
            "secrets": [],
            "timeout": 3600,
            "schedule": {"cron": "0 9 * * *", "enabled": False},
        }
        resp = self.client.post("/api/pipeline-yaml/generate", json=payload)
        self.assertEqual(resp.status_code, 200, resp.text)
        parsed = _yaml.safe_load(resp.json()["yaml"])
        self.assertEqual(parsed["name"], "")
        self.assertEqual(list(parsed.keys()), ["name", "stages", "jobs", "timeout", "schedule"])
        self.assertNotIn("secrets", parsed)

        # Unset timeout/schedule and null inputs are omitted from the dump.
        bare = {
            "name": "bare-gen",
            "stages": ["build"],
            "jobs": [{"name": "j1", "stage": "build", "script": ["true"], "inputs": None}],
            "secrets": [],
            "timeout": None,
            "schedule": None,
        }
        resp = self.client.post("/api/pipeline-yaml/generate", json=bare)
        self.assertEqual(resp.status_code, 200, resp.text)
        parsed = _yaml.safe_load(resp.json()["yaml"])
        self.assertEqual(list(parsed.keys()), ["name", "stages", "jobs"])
        self.assertNotIn("inputs", parsed["jobs"][0])

    def test_yaml_apply_then_save_rewrites_canonically(self):
        # Backend half of Apply+Save: a string/block script saved through the
        # existing create path is stored as a list; inputs null is omitted
        # from the stored file while [] is kept.
        import yaml as _yaml

        text = (
            "name: roundtrip\nstages: [build, test]\njobs:\n"
            "  - name: compile\n    stage: build\n    script: |\n      echo built\n"
            "  - name: unit\n    stage: test\n    script: [echo tested]\n    inputs: []\n"
        )
        checked = self.client.post("/api/pipeline-yaml/validate", json={"yaml": text})
        self.assertEqual(checked.status_code, 200, checked.text)
        created = self.client.post("/api/pipelines", json=checked.json())
        self.assertEqual(created.status_code, 201, created.text)
        stored = _yaml.safe_load(
            (config.DEFINITIONS_ROOT / "roundtrip.yml").read_text(encoding="utf-8")
        )
        self.assertEqual(list(stored.keys()), ["name", "stages", "jobs"])
        self.assertEqual(stored["jobs"][0]["script"], ["echo built\n"])
        self.assertNotIn("inputs", stored["jobs"][0])
        self.assertEqual(stored["jobs"][1]["inputs"], [])

    # -- #3 & #4: Get & Update (PUT) ---------------------------------------

    def test_get_and_put_pipeline(self):
        self.client.post("/api/pipelines", json=_sample_pipeline("api-service"))

        got = self.client.get("/api/pipelines/api-service")
        self.assertEqual(got.status_code, 200)
        data = got.json()
        self.assertEqual(data["name"], "api-service")
        self.assertEqual(data["status"], "IDLE")
        self.assertFalse(data["is_active"])
        self.assertEqual(data["secrets"], ["API_TOKEN"])

        # 404 on unknown pipeline.
        self.assertEqual(self.client.get("/api/pipelines/missing").status_code, 404)

        # Update in place.
        updated = _sample_pipeline("api-service", script=["echo updated"])
        updated["secrets"] = ["NEW_SECRET"]
        put = self.client.put("/api/pipelines/api-service", json=updated)
        self.assertEqual(put.status_code, 200)

        reloaded = self.client.get("/api/pipelines/api-service").json()
        self.assertEqual(reloaded["secrets"], ["NEW_SECRET"])
        self.assertEqual(reloaded["jobs"][0]["script"], ["echo updated"])

        # Renaming via PUT succeeds when target name is available.
        renamed = _sample_pipeline("different-name", script=["echo renamed"])
        ren = self.client.put("/api/pipelines/api-service", json=renamed)
        self.assertEqual(ren.status_code, 200)
        self.assertEqual(ren.json()["name"], "different-name")
        self.assertFalse((config.DEFINITIONS_ROOT / "api-service.yml").exists())
        self.assertTrue((config.DEFINITIONS_ROOT / "different-name.yml").is_file())
        self.assertEqual(self.client.get("/api/pipelines/api-service").status_code, 404)
        self.assertEqual(
            self.client.get("/api/pipelines/different-name").json()["jobs"][0]["script"],
            ["echo renamed"],
        )

        # Renaming onto an existing pipeline returns 409.
        self.client.post("/api/pipelines", json=_sample_pipeline("taken-name"))
        conflict = self.client.put(
            "/api/pipelines/different-name", json=_sample_pipeline("taken-name")
        )
        self.assertEqual(conflict.status_code, 409)

    # -- #5: Duplicate -----------------------------------------------------

    def test_duplicate_pipeline(self):
        self.client.post("/api/pipelines", json=_sample_pipeline("svc"))

        d1 = self.client.post("/api/pipelines/svc/duplicate")
        self.assertEqual(d1.status_code, 201)
        self.assertEqual(d1.json()["name"], "svc-copy")
        self.assertTrue((config.DEFINITIONS_ROOT / "svc-copy.yml").is_file())

        # Second duplicate auto-increments to svc-copy-2.
        d2 = self.client.post("/api/pipelines/svc/duplicate")
        self.assertEqual(d2.status_code, 201)
        self.assertEqual(d2.json()["name"], "svc-copy-2")

        # Explicit target name.
        d3 = self.client.post("/api/pipelines/svc/duplicate", json={"name": "svc-custom"})
        self.assertEqual(d3.status_code, 201)
        self.assertEqual(d3.json()["name"], "svc-custom")

        # Explicit collision returns 409.
        d_col = self.client.post("/api/pipelines/svc/duplicate", json={"name": "svc-custom"})
        self.assertEqual(d_col.status_code, 409)

    # -- #6: Delete --------------------------------------------------------

    def test_delete_idle_and_block_when_running(self):
        self.client.post("/api/pipelines", json=_sample_pipeline("disposable"))
        res = self.client.delete("/api/pipelines/disposable")
        self.assertIn(res.status_code, (200, 204))
        self.assertFalse((config.DEFINITIONS_ROOT / "disposable.yml").exists())

        # Create a slow pipeline, start it, and verify DELETE returns 409.
        slow = {
            "name": "busy-pipe",
            "stages": ["run"],
            "jobs": [{"name": "wait", "stage": "run", "script": ["sleep 30"]}],
            "secrets": [],
        }
        self.client.post("/api/pipelines", json=slow)
        self.assertEqual(self.client.post("/api/pipelines/busy-pipe/run").status_code, 200)
        _poll_until(lambda: self.client.get("/api/pipelines/busy-pipe").json()["is_active"])

        blocked = self.client.delete("/api/pipelines/busy-pipe")
        self.assertEqual(blocked.status_code, 409)

        # Clean up via cancel.
        self.assertEqual(self.client.post("/api/pipelines/busy-pipe/cancel").status_code, 200)

    # -- #7 & #10: Run, Confirm Re-run, and Historical Logs ----------------

    def test_run_confirm_rerun_and_logs(self):
        self.client.post("/api/pipelines", json=_sample_pipeline("fast"))
        started = self.client.post("/api/pipelines/fast/run")
        self.assertEqual(started.status_code, 200)

        def is_success():
            p = self.client.get("/api/pipelines/fast").json()
            return p["status"] == "SUCCESS"

        _poll_until(is_success, timeout=10.0)

        # Historical logs + ?q= search.
        logs = self.client.get("/api/pipelines/fast/stages/build/jobs/compile/logs")
        self.assertEqual(logs.status_code, 200)
        self.assertIn("build-ok", logs.json()["content"])

        filtered = self.client.get(
            "/api/pipelines/fast/stages/build/jobs/compile/logs?q=BUILD-OK"
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertIn("build-ok", filtered.json()["content"])

        # Re-run without confirm -> 409 with needs_confirm=True.
        warn = self.client.post("/api/pipelines/fast/run")
        self.assertEqual(warn.status_code, 409)
        self.assertTrue(warn.json().get("needs_confirm"))

        # Re-run with confirm=True -> succeeds.
        rerun = self.client.post("/api/pipelines/fast/run", json={"confirm": True})
        self.assertEqual(rerun.status_code, 200)
        _poll_until(is_success, timeout=10.0)

    def test_resume_from_stage_preserves_earlier_outputs(self):
        marker = config.WORK_ROOT / "allow-verify"
        pipeline = {
            "name": "partial-resume",
            "stages": ["prepare", "compile", "verify", "package", "deploy"],
            "jobs": [
                {
                    "name": "job",
                    "stage": "prepare",
                    "script": [
                        f"echo run >> {config.WORK_ROOT / 'prepare-runs'}",
                        "echo prepared > artifact.txt",
                    ],
                },
                {
                    "name": "job",
                    "stage": "compile",
                    "script": [
                        f"echo run >> {config.WORK_ROOT / 'compile-runs'}",
                        "echo compiled > artifact.txt",
                    ],
                },
                {
                    "name": "job",
                    "stage": "verify",
                    "script": [f'test -f "{marker}"'],
                },
                {"name": "job", "stage": "package", "script": ["echo packaged"]},
                {"name": "job", "stage": "deploy", "script": ["echo deployed"]},
            ],
            "secrets": [],
        }
        self.client.post("/api/pipelines", json=pipeline)

        missing_output = self.client.post(
            "/api/pipelines/partial-resume/run",
            json={"from_stage": "verify", "confirm": True},
        )
        self.assertEqual(missing_output.status_code, 409)

        self.assertEqual(self.client.post("/api/pipelines/partial-resume/run").status_code, 200)
        _poll_until(
            lambda: self.client.get("/api/pipelines/partial-resume").json()["status"] == "FAILED"
        )

        prepare_output = config.PIPELINE_ROOT / "partial-resume" / "prepare" / "job" / "artifact.txt"
        compile_output = config.PIPELINE_ROOT / "partial-resume" / "compile" / "job" / "artifact.txt"
        self.assertEqual(prepare_output.read_text().strip(), "prepared")
        self.assertEqual(compile_output.read_text().strip(), "compiled")

        needs_confirm = self.client.post(
            "/api/pipelines/partial-resume/run", json={"from_stage": "verify"}
        )
        self.assertEqual(needs_confirm.status_code, 409)
        self.assertTrue(needs_confirm.json()["needs_confirm"])

        marker.touch()
        resumed = self.client.post(
            "/api/pipelines/partial-resume/run",
            json={"from_stage": "verify", "confirm": True},
        )
        self.assertEqual(resumed.status_code, 200)
        _poll_until(
            lambda: self.client.get("/api/pipelines/partial-resume").json()["status"] == "SUCCESS"
        )

        self.assertEqual(prepare_output.read_text().strip(), "prepared")
        self.assertEqual(compile_output.read_text().strip(), "compiled")
        self.assertEqual((config.WORK_ROOT / "prepare-runs").read_text().splitlines(), ["run"])
        self.assertEqual((config.WORK_ROOT / "compile-runs").read_text().splitlines(), ["run"])

        # Reused jobs keep SUCCESS and carry a reused flag; rerun jobs do not.
        listing = self.client.get("/api/pipelines?q=partial-resume").json()["pipelines"]
        stages = {s["name"]: s["jobs"][0] for s in listing[0]["stages"]}
        self.assertEqual(stages["prepare"]["status"], "SUCCESS")
        self.assertTrue(stages["prepare"]["reused"])
        self.assertTrue(stages["compile"]["reused"])
        self.assertFalse(stages["verify"]["reused"])

    def test_from_stage_refused_when_earlier_job_failed(self):
        pipeline = {
            "name": "failed-earlier",
            "stages": ["build", "test", "deploy"],
            "jobs": [
                {"name": "compile", "stage": "build", "script": ["echo ok"]},
                {"name": "unit", "stage": "test", "script": ["exit 1"]},
                {"name": "ship", "stage": "deploy", "script": ["echo shipped"]},
            ],
        }
        self.client.post("/api/pipelines", json=pipeline)
        self.client.post("/api/pipelines/failed-earlier/run")
        _poll_until(
            lambda: self.client.get("/api/pipelines/failed-earlier").json()["status"] == "FAILED"
        )
        # The test stage folder exists, but its job failed: nothing to reuse.
        self.assertTrue((config.PIPELINE_ROOT / "failed-earlier" / "test").is_dir())

        refused = self.client.post(
            "/api/pipelines/failed-earlier/run",
            json={"from_stage": "deploy", "confirm": True},
        )
        self.assertEqual(refused.status_code, 409)
        self.assertIn("test", refused.json()["detail"])

    def test_inputs_round_trip_and_output_rejected(self):
        pipeline = _sample_pipeline("with-inputs")
        pipeline["jobs"][1]["inputs"] = ["build/compile"]
        self.assertEqual(self.client.post("/api/pipelines", json=pipeline).status_code, 201)
        jobs = self.client.get("/api/pipelines/with-inputs").json()["jobs"]
        self.assertIsNone(jobs[0]["inputs"])
        self.assertEqual(jobs[1]["inputs"], ["build/compile"])

        legacy = _sample_pipeline("legacy-output")
        legacy["jobs"][0]["output"] = "out.txt"
        self.assertEqual(self.client.post("/api/pipelines", json=legacy).status_code, 422)

    def test_result_endpoint_returns_redacted_result(self):
        pipeline = _sample_pipeline(
            "result-api", script=["echo key=$API_TOKEN", "echo plain-line"]
        )
        with patch.dict(os.environ, {"API_TOKEN": "supersecret42"}):
            self.client.post("/api/pipelines", json=pipeline)
            self.client.post("/api/pipelines/result-api/run")
            _poll_until(
                lambda: self.client.get("/api/pipelines/result-api").json()["status"]
                == "SUCCESS"
            )
            res = self.client.get("/api/pipelines/result-api/stages/build/jobs/compile/result")

        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertIn("plain-line", body["content"])
        self.assertNotIn("supersecret42", body["content"])
        self.assertEqual(body["warnings"], [])
        # The raw file on disk is untouched.
        raw = config.PIPELINE_ROOT / "result-api" / "build" / "compile" / "result.md"
        self.assertIn("supersecret42", raw.read_text())

        missing = self.client.get("/api/pipelines/result-api/stages/build/jobs/nope/result")
        self.assertEqual(missing.status_code, 404)

    def test_logs_strip_ansi_escape_sequences(self):
        log_dir = config.CONTROL_ROOT / "ansi-pipe" / "implement" / "code"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "console.log").write_bytes(
            b"\x1b[34mCopilot\x1b[m \x1b[2;90muses AI.\x1b[m\r\n"
            b"\x1b[?25l\x1b[26;2H\x1b[0;94mReady\x1b[m\r\n"
        )

        res = self.client.get("/api/pipelines/ansi-pipe/stages/implement/jobs/code/logs")
        self.assertEqual(res.status_code, 200)
        content = res.json()["content"]
        self.assertNotIn("\x1b", content)
        self.assertIn("Copilot uses AI.", content)
        self.assertIn("Ready", content)

        filtered = self.client.get(
            "/api/pipelines/ansi-pipe/stages/implement/jobs/code/logs?q=Copilot+uses"
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.json()["content"], "Copilot uses AI.")

        raw = self.client.get(
            "/api/pipelines/ansi-pipe/stages/implement/jobs/code/logs?raw=1"
        )
        self.assertEqual(raw.status_code, 200)
        self.assertIn("\x1b[34mCopilot\x1b[m", raw.json()["content"])
        self.assertIn("\x1b[26;2H", raw.json()["content"])

    # -- #8 & #9: Cancel and Resume ----------------------------------------

    def test_cancel_active_run(self):
        slow = {
            "name": "cancellable",
            "stages": ["run"],
            "jobs": [{"name": "sleeper", "stage": "run", "script": ["sleep 30"]}],
            "secrets": [],
        }
        self.client.post("/api/pipelines", json=slow)

        # Cancel before running -> 409.
        self.assertEqual(self.client.post("/api/pipelines/cancellable/cancel").status_code, 409)

        self.assertEqual(self.client.post("/api/pipelines/cancellable/run").status_code, 200)
        _poll_until(
            lambda: self.client.get("/api/pipelines/cancellable").json()["status"] == "RUNNING"
        )

        res = self.client.post("/api/pipelines/cancellable/cancel")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            self.client.get("/api/pipelines/cancellable").json()["status"],
            "CANCELLED",
        )

    def test_timeout_terminates_running_job(self):
        pipe = {
            "name": "resumable",
            "stages": ["run"],
            "jobs": [{"name": "step", "stage": "run", "script": ["sleep 2", "echo done"]}],
            "secrets": [],
        }
        self.client.post("/api/pipelines", json=pipe)

        # Resume when not timed out -> 409.
        self.assertEqual(self.client.post("/api/pipelines/resumable/resume").status_code, 409)

        with patch.object(config, "TIMEOUT_SECONDS", 1):
            self.assertEqual(self.client.post("/api/pipelines/resumable/run").status_code, 200)
            _poll_until(
                lambda: (
                    self.client.get("/api/pipelines/resumable").json()["status"] == "TIMEDOUT"
                    and self.app.state.pipelines.live["resumable"].stages[0].jobs[0].pty.exit_code is not None
                ),
                timeout=5.0,
            )

        job = self.app.state.pipelines.live["resumable"].stages[0].jobs[0]
        self.assertEqual(job.status.value, "TIMEDOUT")
        self.assertNotEqual(job.pty.exit_code, 0)

    # -- #11: WebSocket Terminal (live PTY + stdin + resize) ---------------

    def test_ws_terminal_streams_and_accepts_stdin_and_resize(self):
        interactive = {
            "name": "interactive",
            "stages": ["ask"],
            "jobs": [
                {
                    "name": "prompt",
                    "stage": "ask",
                    "script": ['echo "READY"', 'read -r ans', 'echo "ANSWER:$ans"'],
                }
            ],
            "secrets": [],
        }
        self.client.post("/api/pipelines", json=interactive)
        self.assertEqual(self.client.post("/api/pipelines/interactive/run").status_code, 200)

        collected = ""
        with self.client.websocket_connect(
            "/ws/pipelines/interactive/stages/ask/jobs/prompt/terminal"
        ) as ws:
            # Resize should be accepted cleanly.
            ws.send_text(json.dumps({"type": "resize", "rows": 30, "cols": 100}))

            # Wait for READY prompt, then send stdin.
            deadline = time.monotonic() + 8.0
            sent_input = False
            while time.monotonic() < deadline and "ANSWER:hello" not in collected:
                msg = ws.receive_text()
                collected += msg
                if "READY" in collected and not sent_input:
                    ws.send_text(json.dumps({"type": "input", "data": "hello\n"}))
                    sent_input = True

        self.assertIn("READY", collected)
        self.assertIn("ANSWER:hello", collected)
        _poll_until(
            lambda: self.client.get("/api/pipelines/interactive").json()["status"] == "SUCCESS",
            timeout=5.0,
        )

    # -- #12: SSE Events ---------------------------------------------------

    def test_sse_events_initial_snapshot(self):
        self.client.post("/api/pipelines", json=_sample_pipeline("sse-pipe"))
        with self.client.stream("GET", "/api/events?once=1") as resp:
            self.assertEqual(resp.status_code, 200)
            self.assertIn("text/event-stream", resp.headers["content-type"])
            lines = [line for line in resp.iter_lines() if line.startswith("data:")]
        self.assertTrue(len(lines) >= 1)
        payload = json.loads(lines[0].removeprefix("data:").strip())
        self.assertIn("pipelines", payload)
        self.assertEqual([p["name"] for p in payload["pipelines"]], ["sse-pipe"])

    # -- #13-#18: Interactive container terminals --------------------------

    def test_interactive_terminals_crud_and_multi_instance(self):
        r0 = self.client.get("/api/terminals")
        self.assertEqual(r0.status_code, 200)
        self.assertEqual(r0.json()["terminals"], [])

        t1 = self.client.post("/api/terminals", json={})
        self.assertEqual(t1.status_code, 201)
        s1 = t1.json()
        self.assertEqual(s1["name"], "terminal-1")
        self.assertEqual(s1["status"], "running")

        t2 = self.client.post("/api/terminals", json={"name": "copilot-auth"})
        self.assertEqual(t2.status_code, 201)
        s2 = t2.json()
        self.assertEqual(s2["name"], "copilot-auth")

        listing = self.client.get("/api/terminals").json()["terminals"]
        self.assertEqual([t["id"] for t in listing], [s1["id"], s2["id"]])

        # Rename works and empty name is rejected.
        ren = self.client.patch(f"/api/terminals/{s1['id']}", json={"name": "editor-shell"})
        self.assertEqual(ren.status_code, 200)
        self.assertEqual(ren.json()["name"], "editor-shell")
        self.assertEqual(
            self.client.patch(f"/api/terminals/{s1['id']}", json={"name": "   "}).status_code,
            422,
        )

        # Restart keeps id and name.
        restarted = self.client.post(f"/api/terminals/{s1['id']}/restart")
        self.assertEqual(restarted.status_code, 200)
        self.assertEqual(restarted.json()["id"], s1["id"])
        self.assertEqual(restarted.json()["name"], "editor-shell")
        self.assertEqual(restarted.json()["status"], "running")

        # Delete removes session; unknown returns 404.
        self.assertEqual(self.client.delete(f"/api/terminals/{s1['id']}").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/terminals/{s1['id']}").status_code, 404)
        self.assertEqual(len(self.client.get("/api/terminals").json()["terminals"]), 1)

    def test_interactive_terminal_ws_io_scrollback_and_origin(self):
        created = self.client.post("/api/terminals", json={"name": "work"}).json()
        sid = created["id"]

        # Cross-origin WebSocket must be rejected.
        with self.assertRaises(Exception):
            with self.client.websocket_connect(
                f"/ws/terminals/{sid}",
                headers={"origin": "https://evil.example"},
            ):
                pass

        # Connect, send command, verify output.
        collected = ""
        with self.client.websocket_connect(f"/ws/terminals/{sid}") as ws:
            ws.send_text(json.dumps({"type": "resize", "rows": 24, "cols": 80}))
            ws.send_text(json.dumps({"type": "input", "data": "echo SANDFAB_SHELL_OK\n"}))
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and "SANDFAB_SHELL_OK" not in collected:
                collected += ws.receive_text()
        self.assertIn("SANDFAB_SHELL_OK", collected)

        # Re-attaching replays scrollback from the still-alive session.
        replayed = ""
        with self.client.websocket_connect(f"/ws/terminals/{sid}") as ws:
            replayed = ws.receive_text()
        self.assertIn("SANDFAB_SHELL_OK", replayed)

    # -- Persisted status after restart ------------------------------------

    def test_job_diagnostics_survive_restart(self):
        from sandfab.web.app import create_app

        url = "/api/pipelines"
        definition = {
            "name": "diagnostics",
            "stages": ["build"],
            "jobs": [
                {"name": "empty", "stage": "build", "script": ["exit 7"]},
                {"name": "broken", "stage": "build", "script": ['mkdir "$RESULT"']},
            ],
        }
        self.assertEqual(self.client.post(url, json=definition).status_code, 201)
        self.client.post(url + "/diagnostics/run")
        _poll_until(
            lambda: self.client.get(url + "/diagnostics").json()["status"] == "FAILED"
        )

        def jobs():
            return self.client.get(url).json()["pipelines"][0]["stages"][0]["jobs"]

        before = jobs()
        self.assertEqual(before[0]["exit_code"], 7)
        self.assertTrue(before[0]["warnings"])
        self.assertTrue(before[1]["error"])
        self.client_cm.__exit__(None, None, None)
        self.client_cm = TestClient(create_app())
        self.client = self.client_cm.__enter__()
        self.assertEqual(jobs(), before)
        result = self.client.get(
            url + "/diagnostics/stages/build/jobs/empty/result"
        ).json()
        self.assertEqual(result["warnings"], before[0]["warnings"])

    def test_restore_and_update_persisted_status(self):
        self.client.post("/api/pipelines", json=_sample_pipeline("synced"))
        # Simulate a prior run recorded on disk while self.app.state.pipelines.live is empty.
        config.RUNS_ROOT.mkdir(parents=True, exist_ok=True)
        (config.RUNS_ROOT / "synced.json").write_text(
            json.dumps(
                {
                    "name": "synced",
                    "status": "SUCCESS",
                    "session": "sandfab-synced",
                    "updated": time.time(),
                    "stages": [
                        {
                            "name": "build",
                            "status": "SUCCESS",
                            "jobs": [{"name": "compile", "status": "SUCCESS"}],
                        },
                        {
                            "name": "test",
                            "status": "SUCCESS",
                            "jobs": [{"name": "unit", "status": "SUCCESS"}],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        listing = self.client.get("/api/pipelines").json()
        p = listing["pipelines"][0]
        self.assertEqual(p["status"], "SUCCESS")
        self.assertEqual(p["completed_stages"], 2)

        # Running from web also updates runs/<name>.json on disk.
        url="/api/pipelines/synced/run"
        warning=self.client.post(url)
        self.assertEqual(warning.status_code,409)
        self.assertTrue(warning.json()["needs_confirm"])
        self.assertEqual(self.client.post(url,json={"confirm":True}).status_code,200)
        _poll_until(
            lambda: self.client.get("/api/pipelines/synced").json()["status"] == "SUCCESS",
            timeout=10.0,
        )
        on_disk = json.loads((config.RUNS_ROOT / "synced.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["status"], "SUCCESS")
        self.assertNotIn("session", on_disk)

    def test_stale_running_status_reconciles_to_orphaned(self):
        self.client.post("/api/pipelines", json=_sample_pipeline("restarted"))
        config.RUNS_ROOT.mkdir(parents=True, exist_ok=True)
        (config.RUNS_ROOT / "restarted.json").write_text(
            json.dumps(
                {
                    "name": "restarted",
                    "status": "RUNNING",
                    "updated": time.time(),
                    "stages": [
                        {"name": "build", "status": "RUNNING", "jobs": [{"name": "compile", "status": "RUNNING"}]},
                        {"name": "test", "status": "PENDING", "jobs": [{"name": "unit", "status": "PENDING"}]},
                    ],
                }
            ),
            encoding="utf-8",
        )
        p = self.client.get("/api/pipelines/restarted").json()
        self.assertEqual(p["status"], "ORPHANED")
        self.assertFalse(p["is_active"])


if __name__ == "__main__":
    unittest.main()
