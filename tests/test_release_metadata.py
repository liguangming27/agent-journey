import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


class ReleaseMetadataTests(unittest.TestCase):
    def test_package_metadata_contains_no_placeholder_repository_owner(self):
        pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
        self.assertNotIn("OWNER/", pyproject)


if __name__ == "__main__":
    unittest.main()