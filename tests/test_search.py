"""Panel search: words in any order, archive full text, origin of a session, Codex cap."""

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from session_tower import library, overview, sources
from session_tower.sources import record

HOST = overview.LOCAL


def key(tool, sid):
    return json.dumps([HOST, tool, sid], separators=(",", ":"))


def make_archive(path, sessions):
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, tool TEXT, project TEXT, title TEXT, "
            "updated TEXT, origin TEXT, parent_session_id TEXT)"
        )
        db.execute(
            "CREATE VIRTUAL TABLE search_index USING fts5(entity_type UNINDEXED, "
            "entity_id UNINDEXED, tool UNINDEXED, project UNINDEXED, title, body, "
            "tokenize='porter unicode61')"
        )
        for sid, title, body, origin in sessions:
            db.execute(
                "INSERT INTO sessions VALUES(?,'claude-code','/repo',?,?,?,NULL)",
                (sid, title, "2026-10-01T10:00:00+00:00", origin),
            )
            db.execute(
                "INSERT INTO search_index VALUES('session',?,'claude-code','/repo',?,?)",
                (sid, title, body),
            )


@unittest.skipUnless(library.HAS_FTS, "SQLite without FTS5")
class SearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.notes = overview.Notes(self.home / "overview.sqlite")
        self.archive = self.home / "index.sqlite"

    def add(self, sid, title, prompt=""):
        row = dict(record(HOST, "claude", sid, "/repo", title, 100), first_prompt=prompt)
        self.rows = [*getattr(self, "rows", []), row]
        self.notes.library.upsert(self.rows, time.time())

    def search(self, query):
        return overview.search(self.notes, query, archive=self.archive)

    def keys(self, query):
        return [h["key"] for h in self.search(query)["hits"]]

    def test_words_match_in_any_order_as_prefix_and_without_filler(self):
        self.add("solar", "Solar Panel einbauen")
        self.add("other", "Terminal Farben")
        self.assertEqual(self.keys("die neue Session panel einb SOLAR"), [key("claude", "solar")])

    def test_a_sentence_without_a_full_match_finds_the_closest_title(self):
        self.add("solar", "Solar Panel einbauen")
        self.add("other", "Farben im Panel")
        self.assertEqual(self.keys("solar panel in auftrag gegeben")[0], key("claude", "solar"))

    def test_conversation_hit_carries_excerpt_and_a_row_for_archive_only_sessions(self):
        make_archive(self.archive, [("old", "Alter Titel", "wir bauen den teich um", "unknown")])
        (hit,) = self.search("teich")["hits"]
        self.assertIn("teich", hit["excerpt"])
        self.assertEqual(hit["row"]["title"], "Alter Titel")
        self.assertTrue(hit["row"]["archived"])
        self.assertEqual(hit["key"], key("claude", "old"))

    def test_a_subagent_hit_counts_for_its_session(self):
        make_archive(
            self.archive,
            [("main", "Haupt", "nichts", "unknown"), ("main:agent-a1", "Kind", "teich", "unknown")],
        )
        self.assertEqual(self.keys("teich"), [key("claude", "main")])

    def test_automated_runs_cannot_use_up_the_limit(self):
        runs = [(f"r{i}", "teich", "teich teich", "exec") for i in range(5)]
        make_archive(self.archive, [*runs, ("mine", "Haus", "ein teich im langen text", "unknown")])
        found = sources.archive_search(self.archive, '"teich"', HOST, limit=2)
        self.assertEqual(found[0][0]["id"], "mine")
        self.assertEqual(len(found), 2)

    def test_automated_runs_cannot_use_up_the_candidates(self):
        runs = [(f"r{i}", "teich", "teich teich", "exec") for i in range(6)]
        make_archive(self.archive, [*runs, ("mine", "Haus", "ein teich im Text", "unknown")])
        found = sources.archive_search(self.archive, '"teich"', HOST, limit=2, candidates=2)
        self.assertEqual(found[0][0]["id"], "mine")

    def test_a_partial_title_does_not_hide_partial_conversations(self):
        self.add("other", "Farben im Panel")
        make_archive(self.archive, [("talk", "Haus", "solar panel einrichten", "unknown")])
        self.assertIn(key("claude", "talk"), self.keys("solar panel auftrag"))

    def test_closest_sessions_without_fts(self):
        self.add("solar", "Solar Panel einbauen")
        with patch.object(library, "HAS_FTS", False):
            self.assertEqual(self.keys("solar auftrag"), [key("claude", "solar")])

    def test_excerpts_are_redacted(self):
        secret = "sk-ant-api03-" + "a1B2" * 12
        make_archive(self.archive, [("s", "T", f"teich key {secret} end", "unknown")])
        self.assertNotIn("a1B2a1B2", json.dumps(self.search("teich")))

    def test_a_broken_archive_keeps_the_title_hits(self):
        self.add("solar", "Solar Panel")
        self.archive.write_text("not a database, but long enough to be read as one" * 20)
        result = self.search("solar")
        self.assertFalse(result["archive_ok"])
        self.assertEqual([h["key"] for h in result["hits"]], [key("claude", "solar")])

    def test_a_gone_session_without_archive_entry_is_not_a_hit(self):
        self.add("solar", "Solar Panel")
        self.notes.library.upsert([], time.time())
        self.assertEqual(self.keys("solar"), [])

    def test_operators_and_quotes_are_plain_text(self):
        self.add("solar", "Solar Panel")
        for query in ('"', "- *", 'solar" OR "x', "NOT", "", "   "):
            self.assertTrue(self.search(query)["ok"])

    def test_a_deleted_session_does_not_come_back_from_the_archive(self):
        make_archive(self.archive, [("old", "Alter Titel", "wir bauen den teich um", "unknown")])
        self.assertEqual(self.keys("teich"), [key("claude", "old")])
        self.notes.forget(key("claude", "old"))
        self.assertEqual(self.keys("teich"), [])
        with patch.object(overview, "ARCHIVE", self.archive), self.assertRaises(ValueError):
            overview.readable_row(self.notes, key("claude", "old"))
        found = dict(key=key("claude", "old"), missing=True, first_prompt="", title="T")
        with patch.object(self.notes.library, "find", return_value=[found]):
            self.assertEqual(self.keys("teich"), [], "a left-over library row")
        path = self.home / "old.jsonl"
        row = dict(record(HOST, "claude", "old", "/r", "T"), source_path=str(path))
        data = dict(host=HOST, rows=[row], sources=[], updated_at=time.time())
        for restored in (False, True):
            if restored:
                path.write_text("{}\n")
            with patch.object(sources, "collect", return_value=dict(data, rows=[dict(row)])):
                self.assertEqual(len(overview.refresh(self.notes)["rows"]), int(restored))

    def test_show_falls_back_to_the_archive(self):
        make_archive(self.archive, [("old", "Alter Titel", "x", "unknown")])
        with (
            patch.object(overview, "ARCHIVE", self.archive),
            patch.object(overview, "RESEARCH_CACHE", self.home / "none.json"),
            patch.object(sources, "print_conversation") as shown,
        ):
            overview.show(self.notes, key("claude", "old"))
            with self.assertRaises(ValueError):
                overview.show(self.notes, key("claude", "missing"))
        self.assertEqual(shown.call_args.args[0]["title"], "Alter Titel")


class ResumeAndPreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def test_resume_starts_in_what_is_left_of_the_folder(self):
        repo = self.home / "projects/repo"
        repo.mkdir(parents=True)
        self.assertEqual(sources.start_dir(str(repo), self.home), repo)
        self.assertEqual(sources.start_dir(str(repo / "gone/deep"), self.home), repo)
        for project in ("/nonexistent/x", "", "relative/path"):
            self.assertEqual(sources.start_dir(project, self.home), self.home)

    def test_tools_that_remember_their_folder_get_the_new_one(self):
        gone = str(self.home / "gone")
        with patch.object(sources.Path, "home", return_value=self.home):
            plans = {
                tool: sources.resume_plan(record(HOST, tool, "abc123", gone, "T"), [], HOST)
                for tool in ("claude", "codex", "pi")
            }
            kept = sources.resume_plan(record(HOST, "codex", "abc123", str(self.home)), [], HOST)
        self.assertEqual(plans["claude"]["argv"], ["claude", "--resume", "abc123"])
        self.assertEqual(plans["codex"]["argv"][-2:], ["-C", str(self.home)])
        self.assertEqual(plans["pi"]["argv"][-2:], ["--cwd", str(self.home)])
        self.assertEqual({p["cwd"] for p in plans.values()}, {str(self.home)})
        self.assertNotIn("-C", kept["argv"])

    def test_preview_has_the_request_and_only_spoken_messages(self):
        path = self.home / "s.jsonl"
        lines = [
            dict(type="user", message=dict(role="user", content="Bau das Haus")),
            dict(
                type="user",
                message=dict(role="user", content="<system-reminder>x</system-reminder>"),
            ),
            dict(
                type="assistant",
                message=dict(role="assistant", content=[dict(type="text", text="Fertig.")]),
            ),
            dict(
                type="user",
                message=dict(role="user", content=[dict(type="tool_result", content="Lärm")]),
            ),
        ]
        path.write_text("\n".join(map(json.dumps, lines)))
        row = dict(
            record(HOST, "claude", "s", "/r", "T"),
            source_path=str(path),
            first_prompt="Bau das Haus",
        )
        shown = sources.preview(row, self.home)
        self.assertEqual(shown["request"], "Bau das Haus")
        self.assertEqual([m["text"] for m in shown["messages"]], ["Bau das Haus", "Fertig."])

    def test_preview_ends_with_the_newest_message_when_the_archive_is_in_sync(self):
        said = [("user" if n % 2 else "assistant", f"Nachricht {n}") for n in range(1, 41)]
        path = self.home / "s.jsonl"
        path.write_text(
            "\n".join(
                json.dumps(dict(type=role, message=dict(role=role, content=text)))
                for role, text in said
            )
        )
        (self.home / ".lore").mkdir(exist_ok=True)
        with sqlite3.connect(self.home / ".lore/index_v2.sqlite") as db:
            db.execute("CREATE TABLE IF NOT EXISTS messages(session_id, seq, role, content)")
            db.executemany(
                "INSERT INTO messages(session_id, seq, role, content) VALUES ('sync', ?, ?, ?)",
                [(n, *message) for n, message in enumerate(said)],
            )
        row = dict(record(HOST, "claude", "s", "/r", "T"), source_path=str(path), lore_id="sync")
        newest = [f"Nachricht {n}" for n in range(35, 41)]
        with patch.object(sources, "connect", side_effect=sqlite3.DatabaseError("malformed")):
            shown = sources.preview(dict(row, first_prompt="Bau das Haus"), self.home)
        self.assertEqual((shown["request"], len(shown["messages"])), ("Bau das Haus", 6))
        other = dict(row, source_path="", lore_id="none", first_prompt="Bau das Haus")
        self.assertEqual(sources.preview(other, self.home)["request"], "Bau das Haus")
        for source in (str(path), ""):  # with the transcript, and from the archive alone
            shown = sources.preview(dict(row, source_path=source), self.home)
            self.assertEqual(shown["request"], "Nachricht 1")
            self.assertEqual([m["text"] for m in shown["messages"]], newest)


class OriginTests(unittest.TestCase):
    def test_runs_started_by_scripts_are_automated(self):
        for fields in (
            dict(headless=True),
            dict(mode="exec"),
            dict(mode="cron"),
            dict(via="cursor-agent"),
            dict(entrypoint="sdk-cli"),
        ):
            self.assertTrue(overview.automated(fields), fields)
        for fields in ({}, dict(mode="cli"), dict(entrypoint="cli"), dict(headless=False)):
            self.assertFalse(overview.automated(fields), fields)

    def test_one_typed_turn_makes_a_claude_session_yours(self):
        def entrypoint(*values):
            lines = [
                json.dumps(dict(type="user", entrypoint=v, message=dict(role="user", content="hi")))
                for v in values
            ]
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "abc.jsonl"
                path.write_text("\n".join(lines))
                return sources.claude_file(path, HOST)["entrypoint"]

        self.assertEqual(entrypoint("sdk-cli", "cli", "sdk-cli"), "cli")
        self.assertEqual(entrypoint("sdk-cli"), "sdk-cli")

    def test_codex_exec_runs_do_not_push_out_interactive_threads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite"
            with sqlite3.connect(path) as db:
                db.execute(
                    "CREATE TABLE threads (id, cwd, title, updated_at, rollout_path, source, archived)"
                )
                db.execute("INSERT INTO threads VALUES('mine','/r','t',1,'','cli',0)")
                for i in range(4):
                    db.execute(
                        "INSERT INTO threads VALUES(?,'/r','t',?,'','exec',0)", (f"x{i}", 10 + i)
                    )
            with patch.object(sources, "LIMIT", 2):
                rows = sources.codex_sessions(path, HOST)
        self.assertEqual([r["id"] for r in rows], ["x3", "x2", "mine"])


if __name__ == "__main__":
    unittest.main()
