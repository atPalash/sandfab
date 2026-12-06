import unittest

from sandfab import registry
from sandfab.models import JobDef, PipelineDef
from sandfab.states import PipelineStatus


class _FakeRun:
    def __init__(self, status):
        self.status = status


def _definition(name="demo"):
    return PipelineDef(
        name=name,
        stages=["build"],
        jobs=[JobDef(name="j", stage="build", script=["echo hi"])],
    )


class RegisterDefinitionTest(unittest.TestCase):
    def setUp(self):
        registry.definitions.clear()
        registry.runs.clear()

    def tearDown(self):
        registry.definitions.clear()
        registry.runs.clear()

    def test_register_and_duplicate_rejected(self):
        registry.register_definition(_definition("demo"))
        self.assertIn("demo", registry.definitions)
        with self.assertRaises(ValueError):
            registry.register_definition(_definition("demo"))


class RerunDecisionTest(unittest.TestCase):
    def setUp(self):
        registry.runs.clear()

    def tearDown(self):
        registry.runs.clear()

    def test_no_run_starts(self):
        self.assertEqual(registry.rerun_decision("demo", confirm=False), "start")

    def test_running_blocks(self):
        registry.runs["demo"] = _FakeRun(PipelineStatus.RUNNING)
        self.assertEqual(registry.rerun_decision("demo", confirm=False), "block")

    def test_timedout_blocks(self):
        registry.runs["demo"] = _FakeRun(PipelineStatus.TIMEDOUT)
        self.assertEqual(registry.rerun_decision("demo", confirm=True), "block")

    def test_finished_without_confirm_warns(self):
        registry.runs["demo"] = _FakeRun(PipelineStatus.SUCCESS)
        self.assertEqual(registry.rerun_decision("demo", confirm=False), "warn")

    def test_finished_with_confirm_clears(self):
        registry.runs["demo"] = _FakeRun(PipelineStatus.FAILED)
        self.assertEqual(registry.rerun_decision("demo", confirm=True), "clear")


if __name__ == "__main__":
    unittest.main()
