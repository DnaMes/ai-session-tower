"""Contracts: no identity guesses, lost notes, shell injection or duplicate writers."""

import json
import os
import sqlite3
import tempfile
import time
import tracemalloc
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from session_tower import outcome as session_outcome
from session_tower import sources
from session_tower.overview import (
    Notes,
    delete_plan,
    index_handoff_rows,
    local_row,
    merge_rows,
    resume_plan,
    retain_source,
    snapshot,
    usage_stats,
)
from session_tower.sources import (
    argument_session,
    claude_file,
    codex_sessions,
    conversation,
    lore_sessions,
    native_binary,
    native_history,
    pi_file,
    record,
)


class OverviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def test_same_repo_title_and_id_across_tools_hosts_do_not_collapse(self):
        a = record("laptop", "claude", "abc", "/repo", "Fix")
        b = record("laptop", "codex", "abc", "/repo", "Fix")
        c = record("remote-box", "claude", "abc", "/repo", "Fix")
        d = record("laptop", "claude", "def", "/repo", "Fix")
        self.assertEqual(len(merge_rows([a, b, c, d])), 4)

    def test_usage_stats_aggregate_known_events_and_keep_unknown_daily_values(self):
        first = record("laptop", "claude", "a", "/one", "A")
        first.update(
            usage=dict(
                total=100,
                input=60,
                output=20,
                cache_read=20,
                cache_write=0,
                reasoning=0,
                requests=2,
                complete=True,
                model="sonnet",
                models=["sonnet"],
                series=[
                    dict(
                        day="2026-09-13",
                        model="sonnet",
                        total=100,
                        input=60,
                        output=20,
                        cache_read=20,
                        cache_write=0,
                        reasoning=0,
                        requests=2,
                    )
                ],
            )
        )
        second = record("laptop", "codex", "b", "/two", "B")
        second.update(
            usage=dict(
                total=500,
                input=100,
                output=50,
                cache_read=350,
                cache_write=0,
                reasoning=10,
                requests=4,
                complete=False,
                model="astra",
                models=["astra"],
                series=[],
            )
        )
        stats = usage_stats([first, second], "2026-09-13")
        self.assertEqual(stats["today"]["total"], 100)
        self.assertEqual(stats["lifetime"]["total"], 600)
        self.assertEqual(stats["lifetime"]["sessions"], 2)
        self.assertEqual(stats["models"][0]["name"], "astra")
        self.assertEqual(stats["coverage"]["complete"], 1)
        self.assertEqual(stats["coverage"]["partial"], 1)
        self.assertIsNone(stats["today"]["estimated_cost"])

    def test_snapshot_exposes_cached_research_watch_without_network(self):
        notes = Notes(self.home / "overview.sqlite")
        research = self.home / "research.json"
        research.write_text(
            json.dumps(
                {"checked_at": 100, "changed": True, "repos": [{"name": "Demo", "status": "ok"}]}
            )
        )
        with patch("session_tower.overview.RESEARCH_CACHE", research):
            result = snapshot(notes)
        self.assertEqual(result["research"]["checked_at"], 100)
        self.assertEqual(result["research"]["repos"][0]["name"], "Demo")

    def test_structured_handoff_metadata_is_indexed_without_raw_body(self):
        row = record("laptop", "codex", "abc", "/repo", "Work")
        messages = [
            {
                "project": "/repo",
                "body": json.dumps(
                    {
                        "schema": 1,
                        "kind": "result",
                        "task_id": "task-1",
                        "lane": "bulk",
                        "status": "succeeded",
                        "started_at": "2026-09-18T10:00:00Z",
                        "finished_at": "2026-09-18T10:00:01Z",
                        "metered": False,
                        "subscription_class": "plan",
                        "provenance": {
                            "client": "codex",
                            "session_id": "session-1",
                            "receipt": "/state/receipt",
                        },
                        "receipt": "/state/receipt",
                    }
                ),
            }
        ]
        with patch("session_tower.overview.decode_message", side_effect=json.loads):
            result = index_handoff_rows([row], messages)[0]
        self.assertEqual(
            {result["task_id"], result["lane"], result["status"], result["receipt"]},
            {"task-1", "bulk", "succeeded", "/state/receipt"},
        )
        self.assertNotIn("body", result)
        uncertain = index_handoff_rows([row], [{"project": "/repo", "body": "not-json"}])[0]
        self.assertTrue(uncertain["uncertain"])

    def test_handoff_metadata_includes_bounded_artifacts_and_provenance(self):
        project = self.home / "repo"
        project.mkdir()
        artifact = project / "result.json"
        row = dict(record("laptop", "codex", "abc", str(project), "Work"), task_id="task-1")
        messages = [
            {
                "id": "message-1",
                "project": str(project),
                "thread_id": "thread-1",
                "sender": "pi",
                "recipient": "codex",
                "created_at": 10,
                "body": json.dumps(
                    {
                        "schema": 1,
                        "kind": "result",
                        "task_id": "task-1",
                        "lane": "bulk",
                        "status": "completed",
                        "project": str(project),
                        "artifacts": [str(artifact)],
                        "provenance": {
                            "client": "pi",
                            "session_id": "pi-session",
                            "receipt": "/private/receipt.json",
                        },
                    }
                ),
            }
        ]
        with patch("session_tower.overview.decode_message", side_effect=json.loads):
            result = index_handoff_rows([row], messages)[0]
        self.assertEqual(result["task_id"], "task-1")
        self.assertEqual(result["artifacts"], [str(artifact)])
        self.assertEqual(
            result["provenance"],
            {"client": "pi", "session_id": "pi-session", "receipt": "/private/receipt.json"},
        )
        self.assertEqual(result["handoff_message_id"], "message-1")
        self.assertEqual(result["handoff_thread_id"], "thread-1")
        self.assertNotIn("body", result)

    def test_two_tasks_in_one_project_correlate_by_task_id(self):
        first = dict(record("laptop", "codex", "native-a", "/repo", "A"), task_id="task-a")
        second = dict(record("laptop", "codex", "native-b", "/repo", "B"), task_id="task-b")
        messages = [
            {
                "id": "message-a",
                "project": "/repo",
                "thread_id": "thread-a",
                "created_at": 10,
                "body": json.dumps(
                    {
                        "schema": 1,
                        "kind": "result",
                        "task_id": "task-a",
                        "lane": "bulk",
                        "status": "completed",
                    }
                ),
            },
            {
                "id": "message-b",
                "project": "/repo",
                "thread_id": "thread-b",
                "created_at": 20,
                "body": json.dumps(
                    {
                        "schema": 1,
                        "kind": "result",
                        "task_id": "task-b",
                        "lane": "review",
                        "status": "failed",
                    }
                ),
            },
        ]
        with patch("session_tower.overview.decode_message", side_effect=json.loads):
            result = index_handoff_rows([first, second], messages)
        self.assertEqual({row["task_id"] for row in result}, {"task-a", "task-b"})
        by_task = {row["task_id"]: row for row in result}
        self.assertEqual(by_task["task-a"]["lane"], "bulk")
        self.assertEqual(by_task["task-b"]["lane"], "review")
        self.assertFalse(by_task["task-a"].get("handoff_uncertain", False))
        self.assertFalse(by_task["task-b"].get("handoff_uncertain", False))

    def test_ambiguous_project_handoff_is_marked_without_misattribution(self):
        rows = [
            record("laptop", "codex", "native-a", "/repo", "A"),
            record("laptop", "codex", "native-b", "/repo", "B"),
        ]
        messages = [
            {
                "id": "message-a",
                "project": "/repo",
                "created_at": 10,
                "body": json.dumps(
                    {
                        "schema": 1,
                        "kind": "result",
                        "task_id": "task-a",
                        "lane": "bulk",
                        "status": "completed",
                    }
                ),
            },
            {
                "id": "message-b",
                "project": "/repo",
                "created_at": 20,
                "body": json.dumps(
                    {
                        "schema": 1,
                        "kind": "result",
                        "task_id": "task-b",
                        "lane": "review",
                        "status": "failed",
                    }
                ),
            },
        ]
        with patch("session_tower.overview.decode_message", side_effect=json.loads):
            result = index_handoff_rows(rows, messages)
        self.assertEqual(len(result), 2)
        for row in result:
            self.assertTrue(row["uncertain"])
            self.assertTrue(row["handoff_uncertain"])
            self.assertNotIn("task_id", row)
            self.assertEqual(row["handoff_candidates"], ["task-a", "task-b"])

    def test_valid_task_message_is_not_treated_as_malformed_result(self):
        row = record("laptop", "codex", "native-a", "/repo", "A")
        task = {
            "schema": 1,
            "kind": "task",
            "task_id": "task-a",
            "sender": "codex",
            "recipient": "pi",
            "project": "/repo",
            "lane": "bulk",
            "prompt_ref": "sha256:abc",
            "session_id": "codex-session",
            "status": "queued",
            "created_at": "2026-09-18T10:00:00Z",
        }
        with patch("session_tower.overview.decode_message", side_effect=json.loads):
            result = index_handoff_rows([row], [{"project": "/repo", "body": json.dumps(task)}])[0]
        self.assertNotIn("uncertain", result)
        self.assertNotIn("handoff_uncertain", result)

    def test_snapshot_consumes_bounded_handoff_metadata(self):
        row = dict(record("laptop", "codex", "abc", "/repo", "Work"), task_id="task-1")
        notes = Notes(self.home / "overview.sqlite")
        notes.save(dict(host="laptop", rows=[row], updated_at=100))
        message = {
            "id": "message-1",
            "project": "/repo",
            "created_at": 10,
            "body": json.dumps(
                {
                    "schema": 1,
                    "kind": "result",
                    "task_id": "task-1",
                    "lane": "bulk",
                    "status": "completed",
                    "output": "private output must not enter overview",
                }
            ),
        }
        with (
            patch("session_tower.overview.read_handoff_messages", return_value=[message]),
            patch("session_tower.overview.decode_message", side_effect=json.loads),
        ):
            result = snapshot(notes)
        indexed = result["rows"][0]
        self.assertEqual(indexed["task_id"], "task-1")
        self.assertEqual(indexed["status"], "completed")
        self.assertNotIn("output", indexed)

    def test_claude_subagent_rows_nest_under_their_session(self):
        parent = record("laptop", "claude", "abc", "/repo", "Main")
        one = record("laptop", "claude", "abc:agent-a1", "/repo", "[subagent agent-a1]")
        two = record("laptop", "claude", "abc:agent-b2", "/repo", "[subagent agent-b2]")
        one["usage"], two["usage"] = dict(total=100), dict(total=None)
        orphan = record("laptop", "claude", "gone:agent-c3", "/repo", "[subagent agent-c3]")
        other_host = record("desk", "claude", "abc:agent-d4", "/repo", "[subagent agent-d4]")
        rows = {r["id"]: r for r in merge_rows([parent, one, two, orphan, other_host])}
        self.assertEqual(rows["abc:agent-a1"]["parent_key"], parent["key"])
        self.assertEqual(rows["abc:agent-b2"]["parent_key"], parent["key"])
        self.assertEqual((rows["abc"]["subagent_rows"], rows["abc"]["subagent_tokens"]), (2, 100))
        self.assertNotIn("parent_key", rows["gone:agent-c3"])  # no parent row: stays visible
        self.assertNotIn("parent_key", rows["abc:agent-d4"])  # the parent lives on another host
        self.assertNotIn("subagent_rows", rows["gone:agent-c3"])

    def test_native_live_enriches_same_id_without_losing_archive_link(self):
        archive = record("laptop", "claude", "abc", "/repo", "Old")
        archive["lore_id"] = "archive-abc"
        native = record("laptop", "claude", "abc", "/repo", "New")
        native.update(live=True, state="idle", pid=42)
        result = merge_rows([archive, native])[0]
        self.assertEqual(
            (result["title"], result["lore_id"], result["pid"]), ("New", "archive-abc", 42)
        )

    def test_lore_project_thread_id_does_not_collapse_native_sessions(self):
        path = self.home / "lore.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE sessions(id,tool,project,thread_id,title,updated,source_path)")
            db.executemany(
                "INSERT INTO sessions VALUES(?,?,?,?,?,?,?)",
                [
                    ("first", "claude-code", "/repo", "project:shared-hash", "First", "", "/one"),
                    ("second", "claude-code", "/repo", "project:shared-hash", "Second", "", "/two"),
                ],
            )
        rows = lore_sessions(path, "laptop")
        native = record("laptop", "claude", "first", "/repo", "New native title")
        result = merge_rows([*rows, native])
        self.assertEqual(len(result), 2)
        first = next(r for r in result if r["id"] == "first")
        self.assertEqual(first["lore_id"], "first")

    def test_annotations_survive_reopen_and_missing_source(self):
        row = record("laptop", "claude", "abc", "/repo", "Original")
        db = self.home / "notes.sqlite"
        Notes(db).annotate(row, title="A useful name", task="open", next_step="Test on laptop")
        result = Notes(db).decorate([])[0]
        self.assertEqual(
            (result["title"], result["task"], result["next_step"]),
            ("A useful name", "open", "Test on laptop"),
        )
        self.assertEqual(result["title_source"], "annotation")
        self.assertFalse(result["live"])
        Notes(db).annotate(row, title="", task="done", next_step="")
        self.assertEqual(Notes(db).decorate([row])[0]["title"], "Original")

    def test_source_failure_keeps_rows_but_not_claim_of_current_liveness(self):
        row = record("remote-box", "claude", "abc", "/repo", "Work")
        row.update(live=True, state="busy", observed_at=100)
        result = retain_source({"rows": [row], "updated_at": 100}, "SSH unavailable", 200)
        self.assertTrue(result["stale"])
        self.assertEqual(result["rows"][0]["state"], "unknown")
        self.assertFalse(result["rows"][0]["live"])
        self.assertEqual(result["updated_at"], 100)

    def test_native_binary_prefers_http_claude_over_frozen_aqua_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for backend in ("claude", "http-claude"):
                binary = home / f".local/share/mise/installs/{backend}/latest/claude"
                binary.parent.mkdir(parents=True)
                binary.write_text("")
            self.assertIn("/http-claude/", native_binary(home, "claude"))

    def test_short_claude_session_gets_native_id_and_topic_without_lore(self):
        path = self.home / "abc.jsonl"
        path.write_text(
            "\n".join(
                json.dumps(d)
                for d in [
                    {
                        "type": "user",
                        "sessionId": "abc",
                        "cwd": "/repo",
                        "message": {"content": "Fix the flickering external monitor"},
                    },
                    {"type": "custom-title", "customTitle": "repo"},
                ]
            )
        )
        row = claude_file(path, "laptop")
        self.assertEqual(row["id"], "abc")
        self.assertEqual(row["title"], "repo")
        self.assertEqual(row["suggested_title"], "Fix the flickering external monitor")
        self.assertEqual(row["first_prompt"], "Fix the flickering external monitor")

    def test_deliberate_native_title_is_not_replaced_by_suggestion(self):
        path = self.home / "abc.jsonl"
        path.write_text(
            "\n".join(
                json.dumps(d)
                for d in [
                    {"type": "user", "cwd": "/repo", "message": {"content": "Hello"}},
                    {"type": "ai-title", "aiTitle": "Automatic topic"},
                    {"type": "custom-title", "customTitle": "My deliberate name"},
                ]
            )
        )
        row = claude_file(path, "laptop")
        self.assertEqual(row["title"], "My deliberate name")
        self.assertEqual(row["suggested_title"], "")

    def test_claude_activity_ignores_metadata_appended_at_exit(self):
        path = self.home / "abc.jsonl"
        path.write_text(
            "\n".join(
                json.dumps(d)
                for d in [
                    {
                        "type": "user",
                        "cwd": "/repo",
                        "timestamp": "2026-10-19T12:02:17.461Z",
                        "message": {"content": "Hello"},
                    },
                    # Claude appends these without a timestamp when it exits at shutdown.
                    {"type": "cost-state", "sessionId": "abc"},
                    {"type": "last-prompt", "lastPrompt": "Hello"},
                ]
            )
        )
        os.utime(path, (1792445914, 1792445914))  # 2026-10-19 21:18:34 local, the shutdown
        row = claude_file(path, "laptop")
        self.assertEqual(row["updated_at"], 1792411337.461)
        # No timestamped entry at all: fall back to the file mtime.
        path.write_text(json.dumps({"type": "cost-state", "sessionId": "abc"}))
        os.utime(path, (1792445914, 1792445914))
        self.assertEqual(claude_file(path, "laptop")["updated_at"], 1792445914)

    def test_codex_uses_name_and_omits_subagents(self):
        path = self.home / "state.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TABLE threads(id,cwd,title,name,updated_at,rollout_path,source,archived)"
            )
            db.executemany(
                "INSERT INTO threads VALUES(?,?,?,?,?,?,?,?)",
                [
                    ("abc", "/repo", "Long initial prompt", "Useful name", 123, "/x", "cli", 0),
                    ("child", "/repo", "Child", None, 124, "/y", '{"subagent":{}}', 0),
                ],
            )
        rows = codex_sessions(path, "laptop")
        self.assertEqual([(r["id"], r["title"]) for r in rows], [("abc", "Useful name")])

    def test_codex_sessions_reads_first_user_message_preview_and_provider(self):
        path = self.home / "state.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TABLE threads(id,cwd,title,name,updated_at,rollout_path,source,archived,"
                "first_user_message,preview,model_provider,git_branch)"
            )
            db.execute(
                "INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "abc",
                    "/repo",
                    "T",
                    None,
                    123,
                    "/x",
                    "cli",
                    0,
                    "Fix the parser key sk-abcdefghijklmnopqrstuvwxyz123456",
                    "Parser preview",
                    "openai",
                    "feat/x",
                ),
            )
        (row,) = codex_sessions(path, "laptop")
        self.assertTrue(row["first_prompt"].startswith("Fix the parser key"))
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz123456", row["first_prompt"])
        self.assertEqual(
            (row["summary"], row["model_provider"], row["git_branch"]),
            ("Parser preview", "openai", "feat/x"),
        )
        # An older database without those columns still reads, with empty values.
        old = self.home / "old.sqlite"
        with closing(sqlite3.connect(old)) as db, db:
            db.execute("CREATE TABLE threads(id,cwd,title,updated_at,rollout_path,source,archived)")
            db.execute("INSERT INTO threads VALUES('o','/r','T',1,'/x','cli',0)")
        (row,) = codex_sessions(old, "laptop")
        self.assertEqual((row["first_prompt"], row["summary"], row["model_provider"]), ("", "", ""))

    def test_codex_sessions_never_loads_whole_first_messages(self):
        path = self.home / "long.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TABLE threads(id,cwd,title,updated_at,rollout_path,source,archived,"
                "first_user_message,preview)"
            )
            text = "word " * 100_000  # 500 kB, three times per thread
            db.executemany(
                "INSERT INTO threads VALUES(?,'/r',?,1,'/x','cli',0,?,?)",
                [(str(i), text, text, text) for i in range(10)],
            )
        tracemalloc.start()
        try:
            rows = codex_sessions(path, "laptop")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual({len(r["first_prompt"]) for r in rows}, {500})
        self.assertEqual({len(r["title"]) for r in rows}, {160})
        self.assertLess(peak, 2_000_000)  # 15 MB when the full columns are read

    def test_codex_sessions_reuses_rows_until_the_db_changes(self):
        path = self.home / "memo.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE threads(id,cwd,title,updated_at,rollout_path,source,archived)")
            db.execute("INSERT INTO threads VALUES('a','/r','T',1,'/x','cli',0)")
        real = sources._codex_sessions
        with patch.object(sources, "_codex_sessions", side_effect=real) as read:
            first = codex_sessions(path, "laptop")
            first[0]["title"] = "mutated by a caller"
            second = codex_sessions(path, "laptop")
            self.assertEqual(read.call_count, 1)
            self.assertEqual(second[0]["title"], "T")
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("INSERT INTO threads VALUES('b','/r','U',2,'/y','cli',0)")
            self.assertEqual(len(codex_sessions(path, "laptop")), 2)
            self.assertEqual(read.call_count, 2)

    def test_claude_first_prompt_skips_wrapped_command_and_caveat_blocks(self):
        path = self.home / "abc.jsonl"

        def user(text):
            return {"type": "user", "cwd": "/repo", "message": {"content": text}}

        path.write_text(
            "\n".join(
                json.dumps(d)
                for d in [
                    user("<local-command-caveat>Caveat: ignore</local-command-caveat>"),
                    user("<command-name>/x</command-name>\n<command-args></command-args>"),
                    user("Base directory for this skill: /tmp/skill"),
                    user("<bare-wrapper>\n[Request interrupted by user]"),
                    user("<task-notification>truncated and never closed " + "x" * 50),
                    user("Real question here <note>drop</note>"),
                    user("Second prompt"),
                ]
            )
        )
        row = claude_file(path, "laptop")
        self.assertEqual(row["first_prompt"], "Real question here")
        self.assertEqual(row["title"], "Real question here")
        # Only slash-command arguments: they are the prompt.
        path.write_text(
            json.dumps(user("<command-name>/go</command-name><command-args>ship it</command-args>"))
        )
        self.assertEqual(claude_file(path, "laptop")["first_prompt"], "ship it")

    def test_pi_session_uses_header_id_not_message_id_or_filename(self):
        path = self.home / "dated-session.jsonl"
        path.write_text(
            "\n".join(
                json.dumps(d)
                for d in [
                    {"type": "session", "id": "native-id", "cwd": "/repo", "version": 3},
                    {
                        "type": "message",
                        "id": "message-id",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "Test routes"}],
                        },
                    },
                ]
            )
        )
        row = pi_file(path, "laptop")
        self.assertEqual(
            (row["id"], row["project"], row["title"]), ("native-id", "/repo", "Test routes")
        )
        self.assertEqual(row["first_prompt"], "Test routes")

    def test_native_history_is_bounded_and_reuses_unchanged_metadata(self):
        from unittest.mock import Mock

        paths = []
        for name in ("a", "b", "c"):
            p = self.home / (name + ".jsonl")
            p.write_text("{}")
            paths.append(p)
        reader = Mock(side_effect=lambda p, h: record(h, "claude", p.stem))
        cache = {}
        rows, info = native_history(paths, "laptop", reader, cache, limit=2)
        self.assertEqual((len(rows), info["omitted"]), (2, 1))
        native_history(paths, "laptop", reader, cache, limit=2)
        self.assertEqual(reader.call_count, 2)
        paths[-1].write_text('{"new":true}')
        native_history(paths, "laptop", reader, cache, limit=2)
        self.assertEqual(reader.call_count, 3)

    def test_resume_passes_exact_id_and_cwd_as_arguments(self):
        project = self.home / "repo ; $(touch owned)"
        project.mkdir()
        sid = "019a2b3c-4d5e-6f70-8192-a3b4c5d6e7f8"
        row = record("laptop", "codex", sid, str(project), "Untrusted")
        result = resume_plan(row, [], local_host="laptop")
        self.assertEqual(result, {"argv": ["codex", "resume", sid], "cwd": str(project)})

    def test_resume_refuses_live_or_uncertain_same_project_process(self):
        row = record("laptop", "codex", "abc", str(self.home), "Work")
        for process in [
            dict(row, live=True),
            dict(row, id="process:42", key="other", live=True, identity_known=False),
        ]:
            with self.assertRaisesRegex(ValueError, "running|active"):
                resume_plan(row, [process], local_host="laptop")

    def test_codex_sandbox_and_resume_name_are_not_native_session_ids(self):
        self.assertEqual(argument_session("codex", ["codex", "-s", "workspace-write"]), "")
        self.assertEqual(argument_session("codex", ["codex", "resume", "My-session"]), "")
        self.assertEqual(argument_session("claude", ["claude", "--resume", "My-session"]), "")
        self.assertEqual(
            argument_session("codex", ["codex", "resume", "019a2b3c-4d5e-6f70-8192-a3b4c5d6e7f8"]),
            "019a2b3c-4d5e-6f70-8192-a3b4c5d6e7f8",
        )

    def test_unknown_writer_blocks_resume_even_when_cwd_is_not_original_project(self):
        row = record("laptop", "codex", "abc", str(self.home), "Work")
        process = dict(
            record("laptop", "codex", "process:42", "/launcher", "Unknown"),
            live=True,
            identity_known=False,
        )
        with self.assertRaises(ValueError):
            resume_plan(row, [process], local_host="laptop")

    def test_cached_file_rows_are_invalidated_for_first_prompt(self):
        self.assertGreaterEqual(session_outcome.SCHEMA, 5)

    def test_generic_title_suggestion_is_display_only(self):
        row = dict(
            record("laptop", "claude", "abc", "/repo", "repo"), suggested_title="Fix screen flicker"
        )
        notes = Notes(self.home / "notes.sqlite")
        result = notes.decorate([row])[0]
        self.assertEqual(
            (result["title"], result["native_title"], result["title_source"]),
            ("Fix screen flicker", "repo", "suggestion"),
        )
        self.assertEqual(row["title"], "repo")

    def test_resume_refuses_option_injection_remote_and_unsupported_tool(self):
        for tool, sid, host in [
            ("claude", "--help", "laptop"),
            ("workplace", "abc", "laptop"),
            ("claude", "abc", "remote-box"),
        ]:
            with self.subTest(tool=tool, sid=sid, host=host), self.assertRaises(ValueError):
                resume_plan(
                    record(host, tool, sid, str(self.home), "Work"), [], local_host="laptop"
                )

    def test_live_signal_does_not_replace_pinned_annotation(self):
        row = record("laptop", "claude", "abc", "/repo", "Native")
        notes = Notes(self.home / "notes.sqlite")
        notes.annotate(row, title="Pinned name", task="open")
        updated = notes.decorate([dict(row, live=True, state="busy")])[0]
        notes.annotate(updated, title="")
        self.assertEqual(notes.decorate([])[0]["title"], "Native")

    def test_failed_local_liveness_probe_never_launches_a_terminal(self):
        from session_tower import overview as o

        row = record(o.LOCAL, "claude", "abc", str(self.home), "Work")
        data = dict(
            host=o.LOCAL, rows=[row], updated_at=100, sources=[dict(name="Claude live", ok=False)]
        )
        notes = Notes(self.home / "notes.sqlite")
        notes.save(data)
        with (
            patch.object(o.sources, "collect", return_value=data),
            patch.object(o, "terminal") as launch,
        ):
            with self.assertRaisesRegex(ValueError, "live status unavailable"):
                o.open_session(notes, row["key"])
            launch.assert_not_called()

    def test_foreign_host_session_is_refused_without_ssh_or_terminal(self):
        from session_tower import overview as o

        row = record("other-host", "claude", "abc", str(self.home), "Work")
        notes = Notes(self.home / "notes.sqlite")
        notes.save(dict(host="other-host", rows=[row], updated_at=o.time.time()))
        with (
            patch.object(o.subprocess, "run") as run,
            patch.object(o, "terminal") as launch,
        ):
            with self.assertRaisesRegex(ValueError, "No native resume adapter"):
                o.open_session(notes, row["key"])
            launch.assert_not_called()
            run.assert_not_called()

    def test_resume_goes_through_the_users_wrapper_if_it_is_executable(self):
        from session_tower import overview as o

        command = ["/opt/bin/codex", "resume", "ses_x"]
        wrapper = self.home / ".config/session-tower/resume-wrapper"
        with patch.object(o.Path, "home", return_value=self.home):
            self.assertEqual(o.with_user_environment(command), command)
            wrapper.parent.mkdir(parents=True)
            wrapper.write_text("#!/bin/sh\n")
            self.assertEqual(o.with_user_environment(command), command)
            wrapper.chmod(0o700)
            self.assertEqual(o.with_user_environment(command), [str(wrapper), *command])

    def test_held_resume_lock_prevents_local_exec(self):
        import fcntl
        import hashlib

        from session_tower import overview as o

        key = "native-key"
        path = self.home / ("resume-" + hashlib.sha256(key.encode()).hexdigest()[:24] + ".lock")
        with path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(o, "STATE", self.home), patch.object(o.os, "execv") as execute:
                with self.assertRaisesRegex(ValueError, "already running"):
                    o.resume_run(None, key)
                execute.assert_not_called()

    def test_focus_refuses_reused_pid_and_ambiguous_windows(self):
        import os

        from session_tower import overview as o

        pid = os.getpid()
        start = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        for recorded_start, clients in [
            ("wrong", []),
            (start, []),
            (start, [{"pid": pid, "address": "0x123"}, {"pid": pid, "address": "0x456"}]),
        ]:
            with (
                self.subTest(start=recorded_start, clients=clients),
                patch.object(o.process, "run", return_value=Mock(stdout=json.dumps(clients))),
                patch.object(o.subprocess, "run") as dispatch,
            ):
                with self.assertRaises(ValueError):
                    o.focus(dict(pid=pid, process_start=recorded_start))
                dispatch.assert_not_called()

    def test_native_conversation_fallback_reads_user_and_assistant_not_tool_payloads(self):
        path = self.home / "conversation.jsonl"
        path.write_text(
            "\n".join(
                json.dumps(x)
                for x in [
                    {"type": "user", "message": {"role": "user", "content": "Help with monitor"}},
                    {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "text", "text": "Check the cable"},
                                {"type": "tool_use", "input": {"secret": "must not appear"}},
                            ],
                        },
                    },
                ]
            )
        )
        row = dict(record("laptop", "claude", "abc"), source_path=str(path))
        self.assertEqual(
            conversation(row, self.home),
            [("user", "Help with monitor"), ("assistant", "Check the cable")],
        )

    def test_codex_parent_remains_identifiable_when_child_rollout_is_open(self):
        from session_tower.sources import process_rows

        p = self.home / "42"
        (p / "fd").mkdir(parents=True)
        (p / "cmdline").write_bytes(b"codex\0")
        (p / "cwd").symlink_to(self.home, target_is_directory=True)
        (p / "stat").write_text("42 (codex) S 1 " + "0 " * 17 + "123 0")
        parent_id = "55555555-5555-7555-8555-555555555555"
        parent = "/sessions/rollout-" + parent_id + ".jsonl"
        child = "/sessions/rollout-66666666-6666-7666-8666-666666666666.jsonl"
        (p / "fd/1").symlink_to(parent)
        (p / "fd/2").symlink_to(child)
        rows = process_rows("laptop", self.home, known_paths={parent})
        self.assertEqual([(r["id"], r["identity_known"]) for r in rows], [(parent_id, True)])


class DeletePlanTests(unittest.TestCase):
    """delete_plan is the only gate before files are removed: it must refuse everything odd."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()

    def transcript(self, relative):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n")
        return path

    def test_claude_transcript_and_sidecar_directory(self):
        sid = "44444444-4444-4444-8444-444444444444"
        path = self.transcript(f".claude/projects/-tmp-x/{sid}.jsonl")
        sidecar = path.with_suffix("")
        sidecar.mkdir()
        (sidecar / "subagent.jsonl").write_text("{}\n")
        plan = delete_plan(dict(tool="claude", id=sid, source_path=str(path)), self.home)
        self.assertEqual(plan, dict(kind="files", paths=[path, sidecar]))

    def test_codex_and_pi_transcripts_need_id_in_name(self):
        codex = self.transcript(".codex/sessions/2026/09/21/rollout-77777777-7777.jsonl")
        self.assertEqual(
            delete_plan(dict(tool="codex", id="77777777-7777", source_path=str(codex)), self.home),
            dict(kind="files", paths=[codex]),
        )
        with self.assertRaises(ValueError):
            delete_plan(dict(tool="codex", id="other-id", source_path=str(codex)), self.home)
        pi = self.transcript(".pi/agent/sessions/--x--/2026_abc123.jsonl")
        self.assertEqual(
            delete_plan(dict(tool="pi", id="abc123", source_path=str(pi)), self.home),
            dict(kind="files", paths=[pi]),
        )

    def test_refuses_paths_outside_the_tool_root(self):
        sid = "abc-123"
        elsewhere = self.transcript(f"Documents/{sid}.jsonl")
        with self.assertRaises(ValueError):
            delete_plan(dict(tool="claude", id=sid, source_path=str(elsewhere)), self.home)
        other_tool = self.transcript(f".codex/sessions/{sid}.jsonl")
        with self.assertRaises(ValueError):
            delete_plan(dict(tool="claude", id=sid, source_path=str(other_tool)), self.home)

    def test_refuses_symlinked_and_non_jsonl_transcripts(self):
        sid = "abc-123"
        real = self.transcript(f"Documents/{sid}.jsonl")
        link = self.home / f".claude/projects/p/{sid}.jsonl"
        link.parent.mkdir(parents=True)
        link.symlink_to(real)
        with self.assertRaises(ValueError):
            delete_plan(dict(tool="claude", id=sid, source_path=str(link)), self.home)
        text = self.transcript(f".claude/projects/p/{sid}.txt")
        with self.assertRaises(ValueError):
            delete_plan(dict(tool="claude", id=sid, source_path=str(text)), self.home)
        missing = str(self.home / "missing.jsonl")
        with self.assertRaises(ValueError):
            delete_plan(dict(tool="claude", id=sid, source_path=missing), self.home)

    def test_sidecar_symlink_is_left_alone(self):
        sid = "abc-123"
        path = self.transcript(f".claude/projects/p/{sid}.jsonl")
        target = self.home / "Documents"
        target.mkdir()
        path.with_suffix("").symlink_to(target)
        plan = delete_plan(dict(tool="claude", id=sid, source_path=str(path)), self.home)
        self.assertEqual(plan["paths"], [path])

    def test_unknown_and_retired_tools_are_refused(self):
        with self.assertRaises(ValueError):
            delete_plan(dict(tool="opencode", id="ses_f41296a9dffeX2cKM942N240Nc"), self.home)
        for tool in ("workplace", "gemini"):
            with self.assertRaises(ValueError):
                delete_plan(dict(tool=tool, id="x", source_path="/etc/passwd"), self.home)

    def test_remote_sessions_are_not_touchable(self):
        data = dict(rows=[dict(key="k", host="remote-box", tool="claude", id="x")])
        with self.assertRaises(ValueError):
            local_row(data, "k")


class SafeSummaryBoundTest(unittest.TestCase):
    def test_safe_summary_is_fast_on_huge_input_and_still_redacts_the_head(self):
        started = time.monotonic()
        text = "key sk-livetoken1234567890 " + "word " * 2_000_000
        result = sources.safe_summary(text, 500)
        self.assertLess(time.monotonic() - started, 2)
        self.assertNotIn("sk-livetoken", result)
        self.assertLessEqual(len(result), 500)


if __name__ == "__main__":
    unittest.main()
