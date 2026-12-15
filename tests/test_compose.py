"""Deployment defaults for the unauthenticated dashboard and persistent data."""

import unittest
from pathlib import Path

import yaml


class ComposeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[1] / "compose.yaml"
        cls.compose = yaml.safe_load(path.read_text())
        cls.service = cls.compose["services"]["sandfab"]

    def test_dashboard_is_only_published_on_loopback(self):
        self.assertEqual(self.service["ports"], ["127.0.0.1:${SANDFAB_PORT:-8000}:8000"])
        self.assertNotEqual(self.service.get("network_mode"), "host")

    def test_keep_id_and_persistent_volumes_without_host_binds(self):
        self.assertEqual(self.service["userns_mode"], "keep-id:uid=1000,gid=1000")
        expected = {
            "sandfab-work": "work",
            "sandfab-local": ".local",
            "sandfab-codex": ".codex",
            "sandfab-agents": ".agents",
            "sandfab-copilot": ".copilot",
            "sandfab-claude": ".claude",
            "sandfab-kiro": ".kiro",
            "sandfab-config": ".config",
        }
        self.assertCountEqual(
            self.service["volumes"],
            [f"{name}:/home/sandfab/{dest}" for name, dest in expected.items()],
        )
        for name in expected:
            with self.subTest(volume=name):
                self.assertEqual(self.compose["volumes"][name]["name"], name)
