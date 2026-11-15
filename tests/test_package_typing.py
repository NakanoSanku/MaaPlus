from __future__ import annotations

import unittest
from pathlib import Path


class PackageTypingTests(unittest.TestCase):
    def test_type_marker_is_explicitly_included_by_wheel_configuration(self) -> None:
        root = Path(__file__).resolve().parents[1]
        self.assertTrue((root / "maaplus" / "py.typed").is_file())
        config = (root / "pyproject.toml").read_text(encoding="utf-8")
        wheel_config = config.split("[tool.hatch.build.targets.wheel]", 1)[1].split("\n[", 1)[0]
        self.assertIn('packages = ["maaplus"]', wheel_config)
        self.assertIn('artifacts = ["maaplus/py.typed"]', wheel_config)


