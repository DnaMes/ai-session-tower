"""Starting our own program and the tools', and deleting only what is surely not in use."""

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from session_tower import outcome, overview, sources
from session_tower.sources import record

HOST = overview.LOCAL
overview_notes = overview.Notes
LAUNCHER = Path(__file__).resolve().parents[1] / "bin/session-tower"


class LaunchSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def test_modules_in_the_current_folder_are_not_run(self):
        for name in ("json.py", "session_tower.py", "task_protocol.py", "show.py"):
            (self.home / name).write_text('print("HIJACKED")\n')
        env = dict(os.environ, HOME=str(self.home), SESSION_TOWER_STATE=str(self.home / "state"))
        env.pop("PYTHONPATH", None)
        for command in ([str(LAUNCHER)], overview.own_command()):
            run = subprocess.run(
                [*command, "--help"], cwd=self.home, env=env, capture_output=True, text=True
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertNotIn("HIJACKED", run.stdout)
        with patch.object(overview, "__file__", "/usr/lib/python3/site-packages/s/overview.py"):
            self.assertEqual(
                overview.own_command("x"), [sys.executable, "-P", "-m", "session_tower", "x"]
            )

    @unittest.skipUnless(shutil.which("less"), "needs less")
    def test_view_shows_the_session_with_this_key(self):
        fake = self.home / "tower"
        fake.write_text('#!/bin/sh\nprintf "%s|" "$@"\n')
        fake.chmod(0o755)
        notes = overview.Notes(self.home / "overview.sqlite")
        with (
            patch.object(overview, "terminal") as opened,
            patch.object(overview, "own_command", lambda *args: [str(fake), *args]),
            patch.object(sys, "argv", ["session-tower", "view", '["h","claude","a b"]']),
            patch.object(overview, "STATE", self.home),
            patch.object(overview, "Notes", lambda: notes),  # never the real database
            patch("builtins.print"),
        ):
            overview.main()
        run = subprocess.run(opened.call_args.args[0], capture_output=True, text=True)
        self.assertEqual(run.stdout, 'show|["h","claude","a b"]|')

    def test_pi_and_omp_sessions_open_in_their_own_program(self):
        for folder, argv in (
            (".pi", ["pi", "--session", "abc123"]),
            (".omp", ["omp", "--resume", "abc123"]),
        ):
            row = record(HOST, "pi", "abc123", str(self.home), "T")
            row["source_path"] = f"/home/u/{folder}/agent/sessions/x/abc123.jsonl"
            self.assertEqual(sources.resume_plan(row, [], HOST)["argv"], argv)

    def test_programs_from_path_are_found(self):
        tool = self.home / "bin/codex"
        tool.parent.mkdir()
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
        with (
            patch.dict(os.environ, PATH=str(tool.parent)),
            patch.object(sources.Path, "home", return_value=self.home),
        ):
            self.assertEqual(sources.native_binary(self.home, "codex"), str(tool))
            with self.assertRaises(FileNotFoundError):
                sources.native_binary(self.home, "omp")
            folder = os.getcwd()
            self.addCleanup(os.chdir, folder)
            os.chdir(self.home)
            with patch.dict(os.environ, PATH="bin"), self.assertRaises(FileNotFoundError):
                sources.native_binary(self.home, "codex")

    def test_nothing_is_deleted_while_an_unidentified_process_may_use_it(self):
        path = self.home / ".omp/agent/sessions/x/2026_abc123.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("{}\n")
        row = record(HOST, "pi", "abc123", "/r", "T")
        row["source_path"] = str(path)
        process = dict(record(HOST, "pi", "process:1:2", "/r"), live=True, identity_known=False)
        notes = overview.Notes(self.home / "o.sqlite")
        with patch.object(sources.Path, "home", return_value=self.home):
            with patch.object(overview, "refresh", return_value=dict(rows=[row, process])):
                with self.assertRaisesRegex(ValueError, "might be this session"):
                    overview.delete_session(notes, row["key"])
            self.assertTrue(path.exists())
            notes.annotate(dict(row), title="Mein Titel", task="open")
            with patch.object(overview, "refresh", return_value=dict(rows=[row])):
                overview.delete_session(notes, row["key"])
        self.assertFalse(path.exists())
        self.assertEqual(notes.decorate([]), [], "the note must not bring the row back")

    def test_a_codex_thread_without_its_transcript_is_gone(self):
        sessions = self.home / ".codex/sessions"
        sessions.mkdir(parents=True)
        kept, packed = sessions / "a.jsonl", sessions / "b.jsonl"
        kept.write_text("{}\n")
        Path(f"{packed}.zst").write_text("")
        rows = [
            dict(record(HOST, "codex", p.stem, "/r"), source_path=str(p))
            for p in (kept, packed, sessions / "gone.jsonl")
        ]
        with (
            patch.object(sources, "_codex_sessions", return_value=rows),
            patch.object(sources, "_db_stamp", return_value=1),
        ):
            for _ in ("fresh", "cached"):
                found = sources.codex_sessions(self.home / ".codex/state_5.sqlite", HOST)
                self.assertEqual([r["id"] for r in found], ["a", "b"])

    def test_old_data_does_not_end_a_running_session(self):
        row = dict(live=False, state="unknown", outcome_raw="midturn", updated_at=1)
        self.assertEqual(outcome.finalize(dict(row, stale=True))["outcome"], "")
        self.assertEqual(outcome.finalize(dict(row))["outcome"], "aborted")

    def test_collect_if_older_works_once(self):
        def refresh(notes):
            notes.save(dict(host=HOST, rows=[], sources=[], updated_at=time.time()))

        with (
            patch.object(overview, "STATE", self.home),
            patch.object(overview, "DB", self.home / "o.sqlite"),
            patch.object(overview, "Notes", lambda: overview_notes(self.home / "o.sqlite")),
            patch.object(overview, "refresh", side_effect=refresh) as collected,
            patch.object(sys, "argv", ["session-tower", "collect", "--if-older", "60"]),
            patch("builtins.print"),
        ):
            overview.main()
            overview.main()
        self.assertEqual(collected.call_count, 1)


if __name__ == "__main__":
    unittest.main()
