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

    def test_secrets_validated(self):
        data = _valid_def()
        data["secrets"] = ["bad name"]
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(PipelineDefError):
                load_pipeline_yaml(_write_yaml(tmp, data))
        data = _valid_def()
        data["secrets"] = ["API_TOKEN"]
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                load_pipeline_yaml(_write_yaml(tmp, data)).secrets, ["API_TOKEN"]
            )

    def test_removed_output_key_rejected(self):
        data = _valid_def()
        data["jobs"][0]["output"] = "answer.md"
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(PipelineDefError, "output"):
                load_pipeline_yaml(_write_yaml(tmp, data))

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


class ScriptNormalizationTest(unittest.TestCase):
    def _load(self, script):
        data = _valid_def()
        data["jobs"][0]["script"] = script
        with tempfile.TemporaryDirectory() as tmp:
            return load_pipeline_yaml(_write_yaml(tmp, data)).jobs[0].script

    def test_single_string_becomes_one_element(self):
        self.assertEqual(self._load("echo hi"), ["echo hi"])

    def test_block_string_kept_as_one_element(self):
        block = "for f in *; do\n  echo $f\ndone\n"
        self.assertEqual(self._load(block), [block])

    def test_list_elements_may_contain_newlines(self):
        self.assertEqual(self._load(["a\nb", "c"]), ["a\nb", "c"])

    def test_empty_or_blank_scripts_rejected(self):
        for bad in ("", "   \n  ", [], ["   "]):
            with self.assertRaises(PipelineDefError, msg=repr(bad)):
                self._load(bad)


class InputsValidationTest(unittest.TestCase):
    def _def(self, inputs):
        data = {
            "name": "demo",
            "stages": ["a", "b", "c"],
            "jobs": [
                {"name": "x", "stage": "a", "script": "echo"},
                {"name": "y", "stage": "a", "script": "echo"},
                {"name": "z", "stage": "b", "script": "echo"},
                {"name": "w", "stage": "c", "script": "echo"},
            ],
        }
        if inputs is not ...:
            data["jobs"][3]["inputs"] = inputs
        return data

    def _load(self, inputs):
        with tempfile.TemporaryDirectory() as tmp:
            return load_pipeline_yaml(_write_yaml(tmp, self._def(inputs))).jobs[3]

    def test_omitted_means_default(self):
        self.assertIsNone(self._load(...).inputs)

    def test_empty_list_means_none(self):
        self.assertEqual(self._load([]).inputs, [])

    def test_valid_inputs_keep_yaml_order(self):
        self.assertEqual(
            self._load(["b/z", "a/y", "a/x"]).inputs, ["b/z", "a/y", "a/x"]
        )

    def test_invalid_inputs_rejected(self):
        cases = {
            "bare job name": ["z"],
            "unknown stage": ["nope/z"],
            "unknown job": ["a/nope"],
            "same stage": ["c/w"],
            "later stage": None,  # built below
            "duplicate": ["a/x", "a/x"],
            "too many parts": ["a/x/y"],
        }
        for label, inputs in cases.items():
            data = self._def(inputs if inputs is not None else [])
            if label == "later stage":
                # Job in stage b reads from stage c.
                data["jobs"][2]["inputs"] = ["c/w"]
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(PipelineDefError):
                    load_pipeline_yaml(_write_yaml(tmp, data))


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


class ScheduleValidationTest(unittest.TestCase):
    def test_impossible_date_rejected(self):
        definition = _valid_def()
        definition["schedule"] = {"enabled": True, "cron": "0 0 31 2 *"}
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(PipelineDefError):
                load_pipeline_yaml(_write_yaml(root, definition))


if __name__ == "__main__":
    unittest.main()
