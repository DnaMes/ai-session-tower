"""The panel's catalogues: complete, consistent, and the only place for UI wording."""

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "frontends/omarchy"
PANEL = (ROOT / "Panel.qml").read_text()
EN, DE = (json.loads((ROOT / f"i18n/{code}.json").read_text()) for code in ("en", "de"))
# Keys the panel builds from a prefix: "done." + actionVerb, and messages shown via t(message).
PREFIXED = {
    "done.": ("open", "focus", "folder", "delete", "annotate", "research", "view", "chronik"),
    "msg.": ("armDelete", "loadFailed", "searchFailed", "previewFailed", "actionFailed"),
}
BUILT = {prefix + name for prefix, names in PREFIXED.items() for name in names}


def placeholders(value):
    texts = value.values() if isinstance(value, dict) else [value]
    return {mark for text in texts for mark in re.findall(r"%\d", text)}


class PanelColorTests(unittest.TestCase):
    def test_omarchy_colours_are_qualified(self):
        """Qt 6.12 has its own Color type, which hides the unqualified name."""
        self.assertEqual(re.findall(r"(?<![.\w])Color\.\w+", PANEL), [])


class PanelCatalogueTests(unittest.TestCase):
    def test_both_languages_have_the_same_keys_and_placeholders(self):
        self.assertEqual(set(EN), set(DE))
        for key in EN:
            self.assertEqual(placeholders(EN[key]), placeholders(DE[key]), key)
            self.assertEqual(isinstance(EN[key], dict), isinstance(DE[key], dict), key)

    def test_plural_keys_are_used_with_tn_and_only_they(self):
        for call, key in re.findall(r'strings\.(tn?)\(\s*"([^"]+)"', PANEL):
            self.assertEqual(isinstance(EN.get(key), dict), call == "tn", key)

    def test_used_and_catalogued_keys_match(self):
        used = set(re.findall(r'strings\.tn?\(\s*"([^"]+)"', PANEL))
        self.assertEqual(used - set(EN), set())
        self.assertEqual(set(EN) - used - BUILT, set())
        self.assertEqual(BUILT - set(EN), set())
        for key in BUILT:
            if key.startswith("msg."):
                self.assertIn(f'"{key}"', PANEL)
        self.assertIn('"done." + verb', PANEL)

    def test_no_german_letters_outside_comments(self):
        code = re.sub(r"(?m)(^|\s)//.*$", "", PANEL)
        self.assertEqual(re.findall(r".*[äöüÄÖÜß].*", code), [])


if __name__ == "__main__":
    unittest.main()
