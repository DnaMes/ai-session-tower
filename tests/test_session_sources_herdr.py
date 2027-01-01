"""Contracts: herdr agents become overview rows; odd output never crashes the collector."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from session_tower import sources

FIXTURE = Path(__file__).parent / "fixtures/herdr-api-snapshot-0.9.1.json"


def fixture_snapshot():
    return json.loads(FIXTURE.read_text())["result"]["snapshot"]


class HerdrRowsTests(unittest.TestCase):
    def test_real_snapshot_becomes_one_live_row_with_a_stable_key(self):
        rows = sources.herdr_rows("remote-box", "ai", fixture_snapshot(), now=1000)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["key"], '["remote-box","codex","herdr:ai:w2:p1"]')
        self.assertEqual((row["tool"], row["host"], row["state"]), ("codex", "remote-box", "idle"))
        self.assertTrue(row["live"])
        self.assertEqual(row["title"], "smoke-codex")
        self.assertEqual(row["project"], "/home/u")
        self.assertEqual(
            (row["via"], row["herdr_session"], row["pane"], row["workspace"]),
            ("herdr", "ai", "w2:p1", "pilot-smoke"),
        )
        self.assertEqual((row["updated_at"], row["observed_at"]), (1000, 1000))

    def test_states_map_onto_the_overview_vocabulary(self):
        for herdr_state, expected in (
            ("working", "busy"),
            ("blocked", "waiting"),
            ("idle", "idle"),
            ("done", "done"),
            ("unknown", "unknown"),
            ("something-new", "unknown"),
        ):
            snapshot = {
                "agents": [{"agent": "claude", "pane_id": "w1:p1", "agent_status": herdr_state}]
            }
            self.assertEqual(
                sources.herdr_rows("h", "s", snapshot)[0]["state"], expected, herdr_state
            )

    def test_agents_without_kind_or_pane_are_skipped_and_the_rest_survive(self):
        snapshot = {
            "agents": [
                {"agent": "", "pane_id": "w1:p1"},
                {"agent": "codex"},
                {"agent": "pi", "pane_id": "w1:p2", "agent_status": "working"},
            ]
        }
        rows = sources.herdr_rows("h", "s", snapshot)
        self.assertEqual([r["tool"] for r in rows], ["pi"])

    def test_missing_sections_give_no_rows(self):
        self.assertEqual(sources.herdr_rows("h", "s", {}), [])


class FakeRun:
    """Stand-in for subprocess.run returning canned stdout per argv."""

    def __init__(self, listing, snapshots):
        self.listing, self.snapshots, self.calls = listing, snapshots, []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        if argv[1:4] == ["session", "list", "--json"]:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.listing))
        key = argv[2] if argv[1] == "--session" else "default"
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.snapshots[key]))


class HerdrSessionsTests(unittest.TestCase):
    def envelope(self, snapshot):
        return {
            "id": "cli:api:snapshot",
            "result": {"type": "session_snapshot", "snapshot": snapshot},
        }

    def test_only_running_sessions_are_snapshotted_and_default_has_no_session_flag(self):
        listing = {
            "sessions": [
                {"name": "default", "default": True, "running": True},
                {"name": "ai", "default": False, "running": True},
                {"name": "old", "default": False, "running": False},
            ]
        }
        run = FakeRun(
            listing,
            {"default": self.envelope({"agents": []}), "ai": self.envelope(fixture_snapshot())},
        )
        result = sources.herdr_sessions("/x/herdr", run=run)
        self.assertEqual([name for name, _ in result], ["default", "ai"])
        self.assertIn(["/x/herdr", "api", "snapshot"], run.calls)
        self.assertIn(["/x/herdr", "--session", "ai", "api", "snapshot"], run.calls)
        self.assertNotIn(["/x/herdr", "--session", "old", "api", "snapshot"], run.calls)

    def test_no_running_session_is_an_empty_result_not_an_error(self):
        run = FakeRun({"sessions": [{"name": "default", "default": True, "running": False}]}, {})
        self.assertEqual(sources.herdr_sessions("/x/herdr", run=run), [])

    def test_unexpected_output_is_a_value_error_so_the_source_is_reported_failed(self):
        run = FakeRun(
            {"sessions": [{"name": "ai", "default": False, "running": True}]},
            {"ai": {"result": {}}},
        )
        with self.assertRaises(ValueError):
            sources.herdr_sessions("/x/herdr", run=run)
        run = FakeRun({"sessions": "nope"}, {})
        with self.assertRaises(ValueError):
            sources.herdr_sessions("/x/herdr", run=run)


class HerdrBinaryTests(unittest.TestCase):
    def test_prefers_the_user_install_and_reports_none_without_any(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.enterContext(patch.object(sources, "HERDR_SYSTEM_PATHS", ()))
            home = Path(tmp)
            self.assertIsNone(sources.herdr_binary(home))
            binary = home / ".local/bin/herdr"
            binary.parent.mkdir(parents=True)
            binary.write_text("#!/bin/sh\n")
            self.assertIsNone(sources.herdr_binary(home), "not executable yet")
            binary.chmod(0o755)
            self.assertEqual(sources.herdr_binary(home), str(binary))


if __name__ == "__main__":
    unittest.main()
