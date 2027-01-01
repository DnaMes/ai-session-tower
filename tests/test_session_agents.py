"""Antigravity and Cursor adapters, live detection and outcome derivation (synthetic fixtures)."""

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from session_tower import outcome
from session_tower import overview as session_overview
from session_tower import sources

AGY = "11111111-1111-4111-8111-111111111111"
CHILD = "22222222-2222-4222-8222-222222222222"
NEWEST = "33333333-3333-4333-8333-333333333333"


def agy_db(path):
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT,"
        "step_count INT, last_modified_time TEXT, workspace_uris TEXT, killed INT,"
        "not_fully_idle INT, parent_conversation_id TEXT)"
    )
    rows = [
        (
            AGY,
            "Fix bar",
            "Fix bar",
            40,
            "2026-10-15 23:10:19.163211601+00:00",
            '["file:///home/u/my%20proj"]',
            0,
            0,
            "",
        ),
        (CHILD, "", "", 5, "2026-10-15 23:00:00+00:00", "[]", 1, 0, AGY),
        (NEWEST, "", "Prompt text", 3, "0001-01-01 00:00:00+00:00", "[]", 0, 1, ""),
    ]
    db.executemany("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?)", rows)
    db.commit()
    db.close()


def cursor_db(path):
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE composerHeaders (composerId TEXT PRIMARY KEY, workspaceId TEXT,"
        "createdAt INT, lastUpdatedAt INT, isArchived INT, isSubagent INT, recency INT,"
        "checkpointAt INT, subagentTypeName TEXT, value TEXT)"
    )
    db.execute("CREATE TABLE cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    todos = [{"status": "completed"}, {"status": "pending"}, {"status": "cancelled"}]
    data = {
        "status": "completed",
        "name": "Ship it",
        "subtitle": "Pushed.",
        "todos": todos,
        "subagentComposerIds": ["c2"],
        "generatingBubbleIds": [],
        "blobEncryptionKey": "SECRET-KEY",
        "conversationState": "OPAQUE",
        "workspaceIdentifier": {"uri": {"fsPath": "/home/u/proj"}},
        "modelConfig": {"modelName": "composer-2.5"},
        "totalLinesAdded": 7,
    }
    child = {"status": "none", "name": "sub", "subagentInfo": {"parentComposerId": "c1"}}
    empty = {"status": "none", "name": ""}
    for cid, sub, value in (("c1", 0, data), ("c2", 1, child), ("c3", 0, empty)):
        db.execute(
            "INSERT INTO composerHeaders VALUES (?,?,?,?,?,?,?,?,?,?)",
            (cid, "w", 1, 1792103809215, 0, sub, 0, 0, "", "{}"),
        )
        db.execute(
            "INSERT INTO cursorDiskKV VALUES (?,?)", (f"composerData:{cid}", json.dumps(value))
        )
    db.commit()
    db.close()


class AdapterTests(unittest.TestCase):
    def test_agy_groups_children_and_keeps_lore_tool_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "conversation_summaries.db"
            agy_db(path)
            (Path(tmp) / "history.jsonl").write_text(json.dumps({"conversationId": AGY}) + "\n")
            rows = {r["id"]: r for r in sources.agy_conversations(path, "laptop")}
        self.assertEqual(set(rows), {AGY, NEWEST})  # the child is not a row
        top = rows[AGY]
        self.assertEqual(top["tool"], "antigravity")
        self.assertEqual(top["project"], "/home/u/my proj")
        self.assertEqual(top["subagents"], dict(total=1, running=0, aborted=1))
        self.assertEqual(top["outcome_raw"], "idle")  # never "done": agy has no such state
        self.assertFalse(top["headless"])
        self.assertTrue(rows[NEWEST]["headless"])
        self.assertEqual(rows[NEWEST]["outcome_raw"], "running")
        self.assertEqual(rows[NEWEST]["updated_at"], 0)  # the year-1 sentinel
        self.assertEqual(rows[NEWEST]["title"], "Prompt text")

    def test_cursor_reads_named_fields_only_and_folds_subagents(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.vscdb"
            cursor_db(path)
            rows = sources.cursor_composers(path, "laptop")
        self.assertEqual([r["id"] for r in rows], ["c1"])  # subagent and empty chat dropped
        row = rows[0]
        self.assertEqual(row["outcome_raw"], "done")
        self.assertEqual(row["todos"], dict(total=3, done=1, cancelled=1))
        self.assertEqual(row["subagents"]["total"], 1)
        self.assertEqual(row["project"], "/home/u/proj")
        self.assertNotIn("SECRET-KEY", json.dumps(row))
        self.assertNotIn("OPAQUE", json.dumps(row))

    def test_cursor_cache_follows_db_and_wal_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.vscdb"
            cursor_db(path)
            cache = {}
            first = sources.cursor_cache(path, "laptop", cache)
            cache[f"cursor:{path}"]["rows"] = [{"marker": 1}]
            self.assertEqual(sources.cursor_cache(path, "laptop", cache), [{"marker": 1}])
            Path(str(path) + "-wal").write_bytes(b"x")
            self.assertEqual(sources.cursor_cache(path, "laptop", cache), first)

    def test_open_file_marks_exact_session_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / ".gemini/antigravity-cli/presence" / f"{AGY}.lock"
            lock.parent.mkdir(parents=True)
            with lock.open("w"):
                live = {r["id"]: r for r in sources.file_live_rows("laptop")}
                skipped = sources.file_live_rows("laptop", skip={AGY})
        self.assertTrue(live[AGY]["live"])
        self.assertEqual(live[AGY]["tool"], "antigravity")
        self.assertNotIn(AGY, [r["id"] for r in skipped])

    def test_subagent_files_are_counted_per_claude_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "abc.jsonl"
            transcript.write_text("{}\n")
            folder = Path(tmp) / "abc/subagents"
            folder.mkdir(parents=True)
            (folder / "agent-1.jsonl").write_text("{}\n")
            (folder / "agent-1.meta.json").write_text("{}")
            row = dict(tool="claude", source_path=str(transcript))
            other = dict(tool="antigravity", subagents=dict(total=2))
            result = sources.with_subagent_counts([row, other])
        self.assertEqual(result[0]["subagents"]["total"], 1)
        self.assertEqual(result[1]["subagents"], dict(total=2))


class HermesTests(unittest.TestCase):
    def rec(self, **kw):
        base = dict(
            id="s1",
            source="cli",
            model="m",
            started_at=1000,
            ended_at=None,
            end_reason=None,
            message_count=3,
            tool_call_count=2,
            title="",
            display_name="Chat",
            cwd="/x",
            last_at=1000,
        )
        return {**base, **kw}

    def test_outcome_from_end_reason_and_recency(self):
        def out(**kw):
            return sources.hermes_rows([self.rec(**kw)], "laptop", now=1100)[0]["outcome_raw"]

        self.assertEqual(out(ended_at=1050, end_reason="agent_close"), "done")
        self.assertEqual(out(ended_at=1050, end_reason="startup_orphan_reap"), "aborted")
        self.assertEqual(out(ended_at=1050, end_reason="rate_limit_error"), "failed")
        self.assertEqual(out(), "running")  # open and a message a moment ago
        self.assertEqual(
            sources.hermes_rows([self.rec()], "laptop", now=99999)[0]["outcome_raw"], "idle"
        )

    def test_rows_use_lore_tool_name_and_fixed_fields(self):
        row = sources.hermes_rows([self.rec(title="")], "hermes", now=1100)[0]
        self.assertEqual((row["tool"], row["host"], row["title"]), ("hermes", "hermes", "Chat"))
        self.assertEqual((row["steps"], row["tool_calls"]), (3, 2))

    def test_remote_failure_keeps_the_last_good_rows_as_stale(self):
        cache = {"hermes-remote:h": dict(signature=[0, 2], rows=[dict(id="a", live=True)])}
        with mock.patch.object(sources.subprocess, "run", side_effect=OSError("down")):
            rows = sources.hermes_remote("h", cache, now=1000)
        self.assertTrue(rows[0]["stale"] and not rows[0]["live"])
        with mock.patch.object(sources.subprocess, "run", side_effect=OSError("down")):
            with self.assertRaises(OSError):
                sources.hermes_remote("nobody", {}, now=1000)
        # A failure is cached for a minute: the next pass must not call ssh again.
        cache = {}
        with mock.patch.object(sources.subprocess, "run", side_effect=OSError("down")) as run:
            for now in (1000, 1015, 1030):
                with self.assertRaises(OSError):
                    sources.hermes_remote("h", cache, now=now)
        self.assertEqual(run.call_count, 1)

    def test_claude_agent_is_live_only_with_a_real_process(self):
        sid = "88888888-8888-4888-8888-888888888888"
        with tempfile.TemporaryDirectory() as tmp:
            home, proc = Path(tmp) / "home", Path(tmp) / "proc"
            (home / ".claude/daemon").mkdir(parents=True)
            roster = home / ".claude/daemon/roster.json"

            def process(pid, start):
                (proc / str(pid)).mkdir(parents=True, exist_ok=True)
                # stat fields after the ")" start at field 3; the start time is index 19.
                (proc / str(pid) / "stat").write_text(
                    f"{pid} (claude) " + " ".join(str(start) if i == 19 else "0" for i in range(50))
                )

            def alive(agent):
                return sources.claude_agent_alive(agent, home, proc)

            background = dict(sessionId=sid, kind="background", state="blocked")
            # The daemon died: the listing still names the session, no pid, no roster.
            self.assertFalse(alive(background))
            roster.write_text(
                json.dumps(dict(workers={sid[:8]: dict(sessionId=sid, pid=7, procStart="55")}))
            )
            self.assertFalse(alive(background))  # roster names a worker that is gone
            process(7, 99)
            self.assertFalse(alive(background))  # pid reused by another process
            process(7, 55)
            self.assertTrue(alive(background))
            roster.write_text("not json")
            self.assertFalse(alive(background))
            # Interactive sessions carry their own pid.
            self.assertTrue(alive(dict(sessionId=sid, pid=7)))
            self.assertFalse(alive(dict(sessionId=sid, pid=8)))

    def test_retired_host_snapshot_is_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes = session_overview.Notes(Path(tmp) / "o.sqlite")
            now = time.time()
            for host, age in (("gone", 30 * 86400), ("here", 5)):
                notes.save(dict(host=host, rows=[], updated_at=now - age, sources=[]))
            self.assertEqual(list(notes.cached()), ["here"])


class SettingsAndResumeTests(unittest.TestCase):
    def test_settings_default_persist_and_reject_unknown_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes = session_overview.Notes(Path(tmp) / "o.sqlite")
            self.assertEqual(notes.setting("notify", "on"), "on")
            notes.set_setting("notify", "off")
            self.assertEqual(
                session_overview.Notes(Path(tmp) / "o.sqlite").setting("notify", "on"), "off"
            )
            for bad in (("notify", "maybe"), ("rm -rf", "on")):
                with self.assertRaises(ValueError):
                    notes.set_setting(*bad)
            self.assertEqual(
                session_overview.snapshot(notes)["settings"],
                {"notify": "off", "librarian": "on", "language": "auto"},
            )

    def test_pi_resumes_by_exact_session_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            row = dict(
                host="laptop",
                tool="pi",
                id="99999999-9999-7999-8999-999999999999",
                key="k",
                project=tmp,
            )
            plan = sources.resume_plan(row, [], "laptop")
        self.assertEqual(plan["argv"], ["omp", "--resume", row["id"]])

    def test_a_corrupt_cache_entry_fails_one_source_not_the_collection(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / ".cache/session-tower"
            cache.mkdir(parents=True)
            (cache / "session-file-metadata.json").write_text(json.dumps({"x": 1}))
            data = sources.collect(home=tmp, host="t", include_lore=False)
        self.assertTrue(any(s["name"] == "Claude history" for s in data["sources"]))


class OutcomeTests(unittest.TestCase):
    def test_claude_tail_distinguishes_done_aborted_and_midturn(self):
        done = [dict(type="assistant", stop="end_turn", text="All green.")]
        self.assertEqual(outcome.claude_tail(done)["outcome_raw"], "done")
        self.assertEqual(outcome.claude_tail(done)["summary"], "All green.")
        stop = done + [dict(type="user", message={"content": "[Request interrupted by user]"})]
        self.assertEqual(outcome.claude_tail(stop)["outcome_raw"], "aborted")
        prompt = done + [dict(type="user", message={"content": "next please"})]
        self.assertEqual(outcome.claude_tail(prompt)["outcome_raw"], "midturn")
        tool = [dict(type="assistant", stop="tool_use", text="", todos=[{"status": "completed"}])]
        tail = outcome.claude_tail(tool)
        self.assertEqual(tail["outcome_raw"], "midturn")
        self.assertEqual(tail["todos"], dict(total=1, done=1, cancelled=0))
        ask = [dict(type="assistant", stop="tool_use", text="Which one?", ask=True)]
        self.assertEqual(outcome.claude_tail(ask)["outcome_raw"], "blocked")
        answered = ask + [dict(type="user", message={"content": ""})]  # the tool_result
        self.assertEqual(outcome.claude_tail(answered)["outcome_raw"], "midturn")

    def test_codex_tail_reads_complete_abort_and_plan(self):
        plan = json.dumps({"plan": [{"step": "a", "status": "completed"}, {"status": "pending"}]})
        records = [
            dict(type="event_msg", payload=dict(type="task_started")),
            dict(
                type="response_item",
                payload=dict(type="function_call", name="update_plan", arguments=plan),
            ),
            dict(type="event_msg", payload=dict(type="task_complete", last_agent_message="Done.")),
        ]
        tail = outcome.codex_tail(records)
        self.assertEqual((tail["outcome_raw"], tail["summary"]), ("done", "Done."))
        self.assertEqual(tail["todos"]["total"], 2)
        records.append(dict(type="event_msg", payload=dict(type="turn_aborted")))
        self.assertEqual(outcome.codex_tail(records)["outcome_raw"], "aborted")

    def test_finalize_combines_live_state_and_last_turn(self):
        def fin(**row):
            return outcome.finalize(row, now=1000)["outcome"]

        self.assertEqual(fin(live=True, state="busy"), "running")
        self.assertEqual(fin(live=True, state="idle", outcome_raw="done"), "waiting")
        self.assertEqual(fin(live=True, state="busy", outcome_raw="blocked"), "waiting")
        self.assertEqual(fin(outcome_raw="blocked"), "aborted")
        self.assertEqual(fin(live=True, outcome_raw="waiting"), "waiting")
        self.assertEqual(fin(live=True, outcome_raw="running"), "running")
        self.assertEqual(fin(outcome_raw="done"), "done")
        self.assertEqual(fin(outcome_raw="midturn"), "aborted")  # not live: it died mid-turn
        self.assertEqual(fin(state="timeout"), "failed")
        self.assertEqual(fin(outcome_raw="running", updated_at=900), "running")
        self.assertEqual(fin(outcome_raw="running", updated_at=1), "aborted")
        self.assertEqual(fin(outcome_raw="waiting", updated_at=1), "aborted")

    def test_a_busy_live_session_without_progress_is_stuck(self):
        def fin(**row):
            return outcome.finalize(row, now=10000)["outcome"]

        self.assertEqual(fin(live=True, state="busy", updated_at=9500), "running")
        self.assertEqual(fin(live=True, state="busy", updated_at=1000), "stuck")
        self.assertEqual(fin(live=True, state="idle", updated_at=1000), "waiting")
        self.assertEqual(fin(live=True, state="busy"), "running")  # no timestamp, no claim

    def test_cursor_turn_ended_marker_sets_done_or_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, bad, open_turn = (Path(tmp) / n for n in ("a.jsonl", "b.jsonl", "c.jsonl"))
            ok.write_text('{"type":"x"}\n{"type":"turn_ended","status":"success"}\n')
            bad.write_text('{"type":"turn_ended","status":"error","error":"boom"}\n')
            open_turn.write_text('{"type":"turn_ended","status":"success"}\n{"type":"user"}\n')
            rows = [
                dict(tool="cursor", source_path=str(p), updated_at=i)
                for i, p in enumerate((ok, bad, open_turn))
            ]
            sources.cursor_transcript_outcomes(rows, {})
        self.assertEqual([r.get("outcome_raw") for r in rows], ["done", "failed", None])

    def test_merge_keeps_lore_title_over_an_empty_native_one(self):
        lore = dict(key="k", tool="antigravity", id=AGY, title="From Lore", updated_at=1)
        native = dict(key="k", tool="antigravity", id=AGY, title="", updated_at=2, steps=9)
        merged = session_overview.merge_rows([lore, native])[0]
        self.assertEqual((merged["title"], merged["steps"]), ("From Lore", 9))
        bare = dict(key="j", tool="cursor", id=AGY, title="", updated_at=1)
        self.assertEqual(session_overview.merge_rows([bare])[0]["title"], "cursor · 11111111")


if __name__ == "__main__":
    unittest.main()
