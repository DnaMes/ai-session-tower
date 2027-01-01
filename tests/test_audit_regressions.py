"""Defects found on a day with many parallel sessions; all data is synthetic."""

import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from session_tower import library, outcome, overview, redaction, sources, usage

SID = "11111111-1111-4111-8111-111111111111"


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.project = self.home / ".claude/projects/repo"
        self.project.mkdir(parents=True)

    def subagent(self, name, meta, age=0, folder="subagents"):
        path = self.project / SID / folder / f"agent-{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        message = dict(id="m1", role="assistant", model="group/bulk", usage=dict(input_tokens=7))
        path.write_text(json.dumps(dict(type="assistant", message=message)) + "\n")
        path.with_suffix("").with_suffix(".meta.json").write_text(json.dumps(meta))
        os.utime(path, (time.time() - age,) * 2)

    def parent(self):
        path = self.project / f"{SID}.jsonl"
        path.write_text(json.dumps(dict(type="user", cwd="/repo", message=dict(content="Go"))))
        return dict(sources.claude_file(path, "h"), collection_source="Claude history")

    def test_subagents_are_rows_without_lore_including_workflow_runs(self):
        self.subagent("a1", dict(agentType="Explore", description="Find it", finished=True))
        self.subagent("a2", dict(description="Map"), folder="subagents/workflows/wf_1")
        (self.project / SID / "subagents/workflows/wf_1/journal.jsonl").write_text("{}\n")
        rows = sources.with_subagent_counts([self.parent()])
        self.assertEqual(rows[0]["subagents"]["total"], 2)
        merged = {r["id"]: r for r in overview.merge_rows(rows)}
        self.assertEqual(set(merged), {SID, f"{SID}:agent-a1", f"{SID}:agent-a2"})
        child = merged[f"{SID}:agent-a1"]
        self.assertEqual((child["title"], child["project"]), ("Find it", "/repo"))
        self.assertEqual(child["parent_key"], rows[0]["key"])
        self.assertTrue(all(usage.is_subagent_transcript(r) for r in rows[1:]))

    def test_running_subagents_follow_the_finished_mark_not_two_minutes_of_silence(self):
        self.subagent("a1", dict(finished=True))
        self.subagent("a2", {}, age=300)  # a long tool call
        self.subagent("a3", {}, age=5000)  # killed, never marked
        row = sources.with_subagent_counts([self.parent()])[0]
        self.assertEqual(row["subagents"]["running"], 1)

    def finalized(self, **row):
        base = dict(live=True, state="busy", outcome_raw="midturn", updated_at=1000)
        return outcome.finalize({**base, **row}, now=5000)["outcome"]

    def test_waiting_for_background_work_is_not_stuck(self):
        self.assertEqual(self.finalized(), "stuck")
        self.assertEqual(self.finalized(subagents=dict(last_at=4900)), "running")
        self.assertEqual(self.finalized(state="shell", outcome_raw="done"), "running")

    def test_a_turn_that_ended_in_an_api_error_failed(self):
        path = self.project / f"{SID}.jsonl"
        message = dict(stop_reason="stop_sequence", content=[dict(type="text", text="API Error")])
        path.write_text(json.dumps(dict(type="assistant", isApiErrorMessage=True, message=message)))
        raw = sources.claude_file(path, "h")["outcome_raw"]
        self.assertEqual(raw, "failed")
        self.assertEqual(self.finalized(state="idle", outcome_raw=raw), "failed")
        self.assertEqual(self.finalized(state="idle", outcome_raw="done"), "waiting")

    def test_a_symlinked_project_directory_is_read_once(self):
        self.parent()
        (self.home / ".claude/projects/a-old-name").symlink_to(self.project)
        paths = (self.home / ".claude/projects").glob("*/*.jsonl")
        rows, _ = sources.native_history(paths, "h", sources.claude_file, {})
        self.assertEqual([Path(r["source_path"]).parent.name for r in rows], ["repo"])

    def test_cache_keeps_what_a_pass_can_reuse(self):
        self.parent()
        path = str(self.project / f"{SID}.jsonl")
        self.assertTrue(sources._cache_entry_in_use(path))
        self.assertTrue(sources._cache_entry_in_use(f"codex-tail:{path}"))
        self.assertTrue(sources._cache_entry_in_use("hermes-remote:vm"))
        self.assertFalse(sources._cache_entry_in_use(f"codex-tail:{path}.gone"))

    def test_claude_code_behind_a_gateway_is_not_anthropic(self):
        def provider(model):
            return library.provider(dict(tool="claude", usage=dict(model=model)))

        self.assertEqual(provider("claude-opus-5-6"), "anthropic")
        self.assertEqual(provider(""), "anthropic")
        self.assertEqual(provider("MiniMax-M3.1-Flash"), "minimax")
        self.assertEqual(provider("group/bulk"), "group")
        self.assertEqual(provider("claude/claude-haiku-5-5"), "anthropic")

    def test_unchanged_library_rows_are_not_written_again(self):
        lib = library.Library(self.home / "l.sqlite")
        row = dict(sources.record("h", "claude", "s", "", "Title", 5), usage=dict(model="opus-x"))
        lib.upsert([row], 0)
        with mock.patch.object(lib, "_reindex") as reindex:
            lib.upsert([row], 0)
            self.assertEqual(reindex.call_count, 0)
            lib.upsert([dict(row, title="New")], 0)
            self.assertEqual(reindex.call_count, 1)
        self.assertEqual([r["title"] for r in lib.find(model="opus")], ["New"])
        lib.upsert([], 0)
        self.assertEqual(lib.find(model="opus")[0]["missing"], 1)
        lib.upsert([row], 0)
        self.assertEqual(lib.find(model="opus")[0]["missing"], 0)

    def test_a_claude_model_does_not_trigger_a_relabel(self):
        row = dict(tool="claude", title="t")
        self.assertEqual(library.input_hash(row), library.input_hash(dict(row, model="opus")))
        row["tool"] = "codex"
        self.assertNotEqual(library.input_hash(row), library.input_hash(dict(row, model="gpt")))

    def test_an_unchanged_transcript_costs_no_usage_write(self):
        self.subagent("a1", {})
        path = self.project / SID / "subagents/agent-a1.jsonl"
        with usage.UsageIndex(self.home / "u.sqlite") as index:
            index.scan_file("k", "claude", path)
            first = index.summary("k")
            first["models"].append("caller's own")
            with mock.patch.object(index, "save") as save:
                self.assertEqual(index.scan_file("k", "claude", path), 0)
                self.assertFalse(save.called)
            self.assertEqual(index.summary("k")["models"], ["group/bulk"])
            with path.open("a") as handle:
                message = dict(id="m2", role="assistant", usage=dict(input_tokens=1))
                handle.write(json.dumps(dict(type="assistant", message=message)) + "\n")
            index.scan_file("k", "claude", path)
            self.assertEqual(index.summary("k")["requests"], 2)

    def test_a_pasted_key_never_reaches_a_title(self):
        def mask(text):
            return redaction.mask_credentials(text)

        self.assertEqual(mask("use sk-" + "a1" * 12 + " now"), "use [redacted] now")
        self.assertEqual(
            mask("clone https://me:hunter2@host/x"), "clone https://me:[redacted]@host/x"
        )
        for harmless in ("password reset is broken", "Token budget", "ship pypi-ab1"):
            self.assertEqual(mask(harmless), harmless)

        self.parent()
        path = self.project / f"{SID}.jsonl"
        prompt = "deploy with ghp_" + "b2" * 18
        path.write_text(json.dumps(dict(type="user", cwd="/", message=dict(content=prompt))))
        with mock.patch.object(sources.config, "CACHE", self.home / "cache"):
            rows = sources.collect(self.home, "h", include_lore=False)["rows"]
        title = next(r["title"] for r in rows if r["id"] == SID)
        self.assertEqual(title, "deploy with [redacted]")

    def test_an_old_snapshot_table_is_converted(self):
        path = self.home / "o.sqlite"
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE snapshots (host TEXT PRIMARY KEY,data TEXT)")
        old = dict(host="h", rows=[dict(key="k")], updated_at=9)
        db.execute("INSERT INTO snapshots VALUES('h',?)", (json.dumps(old),))
        db.commit()
        db.close()
        with mock.patch.object(overview.Notes, "_write_snapshot", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                overview.Notes(path)  # interrupted: the next start converts everything
        for _ in range(2):
            self.assertEqual(overview.Notes(path).cached(), {"h": old})


if __name__ == "__main__":
    unittest.main()
