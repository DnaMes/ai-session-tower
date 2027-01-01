"""The archive wired into the engine: refresh upserts, decorate joins, delete cleans, find prints."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from session_tower import overview
from session_tower.library import Library, parse_since
from session_tower.overview import Notes, delete_session, refresh
from session_tower.sources import claude_file, pi_file, record

SRC = str(Path(__file__).resolve().parents[1] / "src")


def claude_row(home, text="Repair the flickering external monitor", **extra):
    path = home / "abc.jsonl"
    path.write_text(
        json.dumps({"type": "user", "cwd": "/nonexistent/repo", "message": {"content": text}})
    )
    return {**claude_file(path, "laptop"), **extra}


class WiringCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.notes = Notes(self.home / "state" / "notes.sqlite")

    def label(self, row, title="Library name", topic="displays", tags=("hw",)):
        self.notes.library.upsert([row], 1.0)
        label = dict(title=title, topic=topic, tags=list(tags), summary="about displays")
        self.notes.library.set_label(row["key"], "h", label, "test", 2.0)

    def collected(self, rows):
        data = dict(host="laptop", updated_at=1.0, rows=rows, sources=[])
        return patch.object(overview.sources, "collect", return_value=data)


class RefreshTests(WiringCase):
    def test_refresh_upserts_library_and_find_returns_row(self):
        row = claude_row(self.home, updated_at=1000.0)
        with self.collected([row]):
            refresh(self.notes)
        found = self.notes.library.find("flickering")
        self.assertEqual([r["key"] for r in found], [row["key"]])
        self.assertEqual(
            (found[0]["provider"], found[0]["project"]), ("anthropic", "/nonexistent/repo")
        )

    def test_vanished_source_stays_archived(self):
        row = claude_row(self.home)
        with self.collected([row]):
            refresh(self.notes)
        with self.collected([]):
            refresh(self.notes)
        self.assertEqual(len(self.notes.library.find("flickering")), 1)


class DecorateTests(WiringCase):
    def test_decorate_sets_provider_and_library_title_priority(self):
        generic = claude_row(self.home)
        self.label(generic)
        result = self.notes.decorate([generic])[0]
        self.assertEqual(result["provider"], "anthropic")
        self.assertEqual(
            (result["title"], result["title_source"], result["topic"], result["tags"]),
            ("Library name", "library", "displays", ["hw"]),
        )
        self.assertEqual(result["library_title"], "Library name")

        # Generic native name replaced by a suggestion: library still wins over the suggestion.
        suggested = dict(generic, title="repo", title_source="custom", suggested_title="Sug")
        self.assertEqual(self.notes.decorate([suggested])[0]["title"], "Library name")

        # A deliberate /rename title outranks the library title.
        custom = dict(generic, title="My rename", title_source="custom", suggested_title="")
        self.assertEqual(self.notes.decorate([custom])[0]["title"], "My rename")

        # A human annotation outranks everything.
        self.notes.annotate(custom, title="Pinned")
        result = self.notes.decorate([custom])[0]
        self.assertEqual((result["title"], result["title_source"]), ("Pinned", "annotation"))

    def test_suggestion_without_library_label_still_wins_over_native(self):
        row = dict(record("laptop", "claude", "abc", "/repo", "repo"), suggested_title="Sug")
        self.assertEqual(self.notes.decorate([row])[0]["title"], "Sug")

    def test_library_title_replaces_only_generic_titles(self):
        cases = {
            "prompt": dict(title_source="prompt", title="Fix the thing"),
            "fallback": dict(title_source="native", title="claude · abcdef12"),
            "native": dict(title_source="native", title="Useful codex name"),
            "automatic": dict(title_source="automatic", title="Automatic topic"),
        }
        for name, change in cases.items():
            with self.subTest(name):
                row = dict(record("laptop", "claude", "abcdef12xx", "/repo", "x"), **change)
                self.label(row)
                title = self.notes.decorate([row])[0]["title"]
                replaced = name in ("prompt", "fallback")
                self.assertEqual(title, "Library name" if replaced else change["title"])

    def test_unlabelled_row_gets_provider_only(self):
        row = record("laptop", "codex", "abc", "/repo", "Named")
        result = self.notes.decorate([row])[0]
        self.assertEqual((result["provider"], result["title"]), ("openai", "Named"))
        self.assertNotIn("topic", result)


class DeleteTests(WiringCase):
    def test_delete_session_removes_library_row(self):
        sid = "44444444-4444-4444-8444-444444444444"
        path = self.home / f".claude/projects/-x/{sid}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("{}\n")
        row = dict(record(overview.LOCAL, "claude", sid, "/repo", "Gone"), source_path=str(path))
        row["summary"] = "gone summary"
        self.notes.library.upsert([row], 1.0)
        data = dict(rows=[row], sources=[dict(name="Claude live", ok=True)])
        with (
            patch.object(overview, "refresh", return_value=data),
            patch.object(Path, "home", return_value=self.home.resolve()),
        ):
            delete_session(self.notes, row["key"])
        self.assertFalse(path.exists())
        self.assertEqual(self.notes.library.find("gone"), [])


class SourceTests(WiringCase):
    def test_claude_file_sets_first_prompt_redacted(self):
        row = claude_row(self.home, text="Use key sk-abc123def456ghi789jkl please")
        self.assertNotIn("sk-abc123", row["first_prompt"])
        self.assertIn("[redacted]", row["first_prompt"])

    def test_first_prompt_is_empty_without_prompt_and_capped_at_500(self):
        path = self.home / "abc.jsonl"
        path.write_text(json.dumps({"type": "custom-title", "customTitle": "x", "cwd": "/r"}))
        self.assertEqual(claude_file(path, "laptop")["first_prompt"], "")
        self.assertEqual(len(claude_row(self.home, text="word " * 400)["first_prompt"]), 500)

    def test_pi_file_sets_first_prompt(self):
        path = self.home / "s.jsonl"
        lines = [
            {"type": "session", "id": "pid", "cwd": "/repo"},
            {
                "type": "message",
                "message": {"role": "user", "content": "Test routes sk-abc123def456ghi789"},
            },
        ]
        path.write_text("\n".join(json.dumps(d) for d in lines))
        prompt = pi_file(path, "laptop")["first_prompt"]
        self.assertTrue(prompt.startswith("Test routes"))
        self.assertNotIn("sk-abc123", prompt)
        path.write_text(json.dumps(lines[0]))
        self.assertEqual(pi_file(path, "laptop")["first_prompt"], "")


class SinceTests(unittest.TestCase):
    def test_parse_since(self):
        self.assertEqual(parse_since("7d", 1_000_000), 1_000_000 - 7 * 86400)
        self.assertEqual(parse_since("12h", 1_000_000), 1_000_000 - 12 * 3600)
        self.assertLess(parse_since("2026-10-01", 0), parse_since("2026-10-02", 0))
        for bad in ("", "7", "yesterday", "-3d"):
            with self.subTest(bad), self.assertRaises(ValueError):
                parse_since(bad, 0)


class CliTests(WiringCase):
    def cli(self, *args):
        state = self.home / "cli"
        env = {**os.environ, "SESSION_TOWER_STATE": str(state), "PYTHONPATH": SRC}
        out = subprocess.run(
            [sys.executable, "-m", "session_tower", *args], capture_output=True, text=True, env=env
        )
        return json.loads(out.stdout)

    def test_cli_find_json_shape(self):
        row = claude_row(self.home, updated_at=1_790_000_000.0)
        Library(self.home / "cli" / "session-overview.sqlite").upsert([row], 1.0)
        out = self.cli("find", "flickering", "--agent", "claude", "--since", "2026-01-01")
        self.assertTrue(out["ok"])
        self.assertEqual(
            sorted(out["results"][0]),
            sorted(
                "key date tool project provider model topic tags title summary".split(),
            ),
        )
        self.assertEqual(out["results"][0]["date"][:4], "2026")
        self.assertEqual(self.cli("find", "nothing-here")["results"], [])
        self.assertEqual(len(self.cli("find", "--limit", "1")["results"]), 1)
        self.assertEqual(self.cli("find", '"', "--since", "later")["ok"], False)


if __name__ == "__main__":
    unittest.main()
