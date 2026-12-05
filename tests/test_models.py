import os
import tempfile
import unittest
from pathlib import Path

import yaml

from sandfab.models import (
    DuplicateKeySafeLoader,
    PipelineDefError,
    is_safe_name,
    load_pipeline_yaml,
)


def _write_yaml(tmpdir: str, data: dict) -> str:
    path = os.path.join(tmpdir, "pipeline.yml")
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(data, fh)
    return path


def _valid_def() -> dict:
    return {
        "name": "demo",
        "stages": ["build", "test"],
        "jobs": [
            {"name": "compile", "stage": "build", "script": ["echo hi"]},
            {"name": "check", "stage": "test", "script": ["echo ok"]},
        ],
    }


class IsSafeNameTest(unittest.TestCase):
    def test_rejects_dangerous_names(self):
        for bad in [".", "..", "...", ".hidden", "-flag", "a b", "a/b", "", "a\tb"]:
            self.assertFalse(is_safe_name(bad), bad)

    def test_rejects_non_str(self):
        self.assertFalse(is_safe_name(None))
        self.assertFalse(is_safe_name(5))

    def test_rejects_too_long(self):
        self.assertFalse(is_safe_name("a" * 101))

    def test_accepts_normal_names(self):
        for good in ["demo", "build_1", "a.b-c", "A", "job01"]:
            self.assertTrue(is_safe_name(good), good)


class PipelineValidationTest(unittest.TestCase):
    def test_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_yaml(tmp, _valid_def())
            definition = load_pipeline_yaml(path)
            self.assertEqual(definition.name, "demo")

    def test_output_and_secrets_validated(self):
        for bad_output in ("../x", "/etc/passwd", ""):
            data = _valid_def()
            data["jobs"][0]["output"] = bad_output
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(PipelineDefError):
                    load_pipeline_yaml(_write_yaml(tmp, data))
        data = _valid_def()
        data["secrets"] = ["bad name"]
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(PipelineDefError):
                load_pipeline_yaml(_write_yaml(tmp, data))
        data = _valid_def()
        data["jobs"][0]["output"] = "out/answer.md"
        data["secrets"] = ["API_TOKEN"]
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                load_pipeline_yaml(_write_yaml(tmp, data)).jobs[0].output,
                "out/answer.md",
            )

    def test_zero_job_stage_rejected(self):
        data = _valid_def()
        data["stages"] = ["build", "test", "deploy"]
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_yaml(tmp, data)
            with self.assertRaises(PipelineDefError):
                load_pipeline_yaml(path)

    def test_six_job_stage_rejected(self):
        data = _valid_def()
        data["jobs"] = [
            {"name": f"j{i}", "stage": "build", "script": ["echo x"]}
            for i in range(6)
        ] + [{"name": "t", "stage": "test", "script": ["echo t"]}]
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_yaml(tmp, data)
            with self.assertRaises(PipelineDefError):
                load_pipeline_yaml(path)

    def test_five_jobs_accepted(self):
        data = _valid_def()
        data["jobs"] = [
            {"name": f"j{i}", "stage": "build", "script": ["echo x"]}
            for i in range(5)
        ] + [{"name": "t", "stage": "test", "script": ["echo t"]}]
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_yaml(tmp, data)
            self.assertIsNotNone(load_pipeline_yaml(path))

    def test_job_unknown_stage_rejected(self):
        data = _valid_def()
        data["jobs"][0]["stage"] = "nope"
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_yaml(tmp, data)
            with self.assertRaises(PipelineDefError):
                load_pipeline_yaml(path)

    def test_duplicate_stage_name_pair_rejected(self):
        data = _valid_def()
        data["jobs"] = [
            {"name": "dup", "stage": "build", "script": ["echo a"]},
            {"name": "dup", "stage": "build", "script": ["echo b"]},
            {"name": "t", "stage": "test", "script": ["echo t"]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_yaml(tmp, data)
            with self.assertRaises(PipelineDefError):
                load_pipeline_yaml(path)

    def test_same_name_different_stages_accepted(self):
        data = _valid_def()
        data["jobs"] = [
            {"name": "same", "stage": "build", "script": ["echo a"]},
            {"name": "same", "stage": "test", "script": ["echo b"]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_yaml(tmp, data)
            self.assertIsNotNone(load_pipeline_yaml(path))

    def test_empty_script_rejected(self):
        data = _valid_def()
        data["jobs"][0]["script"] = []
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_yaml(tmp, data)
            with self.assertRaises(PipelineDefError):
                load_pipeline_yaml(path)

    def test_bad_pipeline_name_rejected(self):
        data = _valid_def()
        data["name"] = ".."
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_yaml(tmp, data)
            with self.assertRaises(PipelineDefError):
                load_pipeline_yaml(path)


class DuplicateKeyLoaderTest(unittest.TestCase):
    def test_duplicate_key_raises(self):
        text = "name: a\nname: b\n"
        with self.assertRaises(PipelineDefError):
            yaml.load(text, Loader=DuplicateKeySafeLoader)

    def test_unique_keys_ok(self):
        text = "name: a\nstages: [x]\n"
        self.assertEqual(yaml.load(text, Loader=DuplicateKeySafeLoader)["name"], "a")


class AssertContainedTest(unittest.TestCase):
    def test_contained_and_violations(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["SANDFAB_WORK_ROOT"] = tmp
            import importlib

            import sandfab.config as config

            importlib.reload(config)
            from sandfab.config import PathSafetyError, WORK_ROOT, assert_contained

            good = WORK_ROOT / "pipeline" / "demo"
            self.assertEqual(assert_contained(good, good), good.resolve())

            # Resolved path differs from intended path.
            with self.assertRaises(PathSafetyError):
                assert_contained(WORK_ROOT / "pipeline" / "x" / "..", good)

            # Target is WORK_ROOT itself (not strictly under it).
            with self.assertRaises(PathSafetyError):
                assert_contained(WORK_ROOT, WORK_ROOT)

            # Target outside WORK_ROOT.
            outside = Path(tmp).parent / "elsewhere"
            with self.assertRaises(PathSafetyError):
                assert_contained(outside, outside)

            del os.environ["SANDFAB_WORK_ROOT"]
            importlib.reload(config)


if __name__ == "__main__":
    unittest.main()
