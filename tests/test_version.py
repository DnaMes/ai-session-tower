from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from session_tower import __version__

ROOT = Path(__file__).resolve().parent.parent


class VersionTest(unittest.TestCase):
    def test_every_manifest_carries_the_same_version(self):
        pyproject = re.search(r'(?m)^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text())
        plugin = json.loads((ROOT / "plugin/.claude-plugin/plugin.json").read_text())
        self.assertEqual(pyproject.group(1), __version__)
        self.assertEqual((ROOT / "VERSION").read_text().strip(), __version__)
        self.assertEqual(plugin["version"], __version__)

    def test_changelog_has_a_section_for_the_current_version(self):
        self.assertEqual(json.loads((ROOT / "manifest.json").read_text())["version"], __version__)
        old = ROOT / "frontends/omarchy/manifest.json"  # not in the public edition
        if old.exists():
            self.assertEqual(json.loads(old.read_text())["version"], __version__)
        self.assertRegex((ROOT / "CHANGELOG.md").read_text(), rf"(?m)^## \[{__version__}\] - ")


if __name__ == "__main__":
    unittest.main()
