import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


class ReleaseMetadataTests(unittest.TestCase):
    def test_package_metadata_contains_no_placeholder_repository_owner(self):
        pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
        self.assertNotIn("OWNER/", pyproject)

    def test_public_repository_and_license_are_finalized(self):
        root = Path(__file__).resolve().parents[1]
        pyproject = (root / "pyproject.toml").read_text()
        readme = (root / "README.md").read_text()
        copyright_notice = (root / "COPYRIGHT").read_text()
        self.assertIn("https://github.com/liguangming27/agent-journey", pyproject)
        self.assertIn("Apache License, Version 2.0", readme)
        self.assertNotIn("candidate license", readme.lower())
        self.assertIn("Copyright 2026 liguangming27", copyright_notice)


if __name__ == "__main__":
    unittest.main()