import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from session_tower import library
from session_tower.library import Library

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]


def make_row(key="a", **extra):
    row = {
        "key": key,
        "host": "h",
        "tool": "claude",
        "cwd": "/nonexistent/proj",
        "model": "claude-opus",
        "updated_at": 1000.0,
        "title": f"title {key}",
        "summary": f"summary {key}",
        "first_prompt": "",
    }
    return {**row, **extra}


class LibraryCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"HOME": str(self.tmp), "GIT_CONFIG_GLOBAL": "/dev/null"})
        env.start()
        self.addCleanup(env.stop)
        self.lib = Library(self.tmp / "state" / "x.sqlite")

    def keys(self, **kw):
        return sorted(r["key"] for r in self.lib.find(**kw))


class TestProvider(unittest.TestCase):
    def test_provider_from_tool_usage_and_model_prefix(self):
        p = library.provider
        self.assertEqual(p({"tool": "claude"}), "anthropic")
        self.assertEqual(p({"tool": "codex"}), "openai")
        self.assertEqual(p({"tool": "cursor"}), "cursor")
        self.assertEqual(p({"tool": "antigravity"}), "google")
        self.assertEqual(p({"tool": "pi", "usage": {"provider": "zai"}, "model": "gpt-5"}), "zai")
        self.assertEqual(p({"tool": "pi", "model": "gpt-5"}), "openai")
        self.assertEqual(p({"tool": "pi", "model": "GLM-4.6"}), "zhipu")
        self.assertEqual(p({"tool": "hermes", "usage": {"model": "kimi-k2"}}), "")
        self.assertEqual(p({"tool": "hermes", "model": "mystery"}), "")
        self.assertEqual(p({"tool": "hermes"}), "")

    def test_provider_prefers_model_provider(self):
        row = {"tool": "codex", "model_provider": "ollama", "usage": {"provider": "zai"}}
        self.assertEqual(library.provider(row), "ollama")
        self.assertEqual(library.provider({"tool": "codex", "model_provider": ""}), "openai")


class TestResolveProject(unittest.TestCase):
    def test_resolve_project_git_toplevel_worktree_and_missing_path(self):
        with (
            tempfile.TemporaryDirectory() as tmp_name,
            mock.patch.dict(os.environ, {"HOME": tmp_name, "GIT_CONFIG_GLOBAL": "/dev/null"}),
        ):
            tmp = Path(tmp_name).resolve()
            repo = tmp / "repo"
            (repo / "sub").mkdir(parents=True)
            subprocess.run([*GIT, "init", "-q", str(repo)], check=True)
            (repo / "f").write_text("x")
            subprocess.run([*GIT, "-C", str(repo), "add", "f"], check=True)
            subprocess.run([*GIT, "-C", str(repo), "commit", "-qm", "m"], check=True)
            wt = tmp / "wt"
            subprocess.run([*GIT, "-C", str(repo), "worktree", "add", "-q", str(wt)], check=True)
            self.assertEqual(library.resolve_project(str(repo / "sub")), str(repo))
            self.assertEqual(library.resolve_project(str(wt)), str(repo))
            plain = tmp / "plain"
            plain.mkdir()
            self.assertEqual(library.resolve_project(str(plain)), str(plain))
            self.assertEqual(library.resolve_project("/no/such/dir"), "/no/such/dir")
            self.assertEqual(library.resolve_project(""), "")

    def test_resolve_project_submodule_is_its_own_toplevel(self):
        with (
            tempfile.TemporaryDirectory() as tmp_name,
            mock.patch.dict(os.environ, {"HOME": tmp_name, "GIT_CONFIG_GLOBAL": "/dev/null"}),
        ):
            tmp = Path(tmp_name).resolve()
            inner, outer = tmp / "inner", tmp / "outer"
            for repo in (inner, outer):
                subprocess.run([*GIT, "init", "-q", str(repo)], check=True)
                (repo / "f").write_text("x")
                subprocess.run([*GIT, "-C", str(repo), "add", "f"], check=True)
                subprocess.run([*GIT, "-C", str(repo), "commit", "-qm", "m"], check=True)
            subprocess.run(
                [*GIT, "-c", "protocol.file.allow=always", "-C", str(outer)]
                + ["submodule", "add", "-q", str(inner), "mod"],
                check=True,
            )
            self.assertEqual(library.resolve_project(str(outer / "mod")), str(outer / "mod"))


class TestStore(LibraryCase):
    def test_upsert_marks_missing_and_keeps_labels(self):
        self.lib.upsert([make_row("a"), make_row("b")], 1.0)
        key_hash = library.input_hash(self.lib.find(agent="claude")[0])
        self.lib.set_label(
            "a", key_hash, {"title": "T", "topic": "t", "tags": ["x"], "summary": "s"}, "fake", 2.0
        )
        self.lib.upsert([make_row("a", title="renamed")], 3.0)
        by_key = {r["key"]: r for r in self.lib.find()}
        self.assertEqual(by_key["a"]["missing"], 0)
        self.assertEqual(by_key["b"]["missing"], 1)
        self.assertEqual(by_key["a"]["title"], "renamed")
        self.assertEqual(by_key["a"]["library_title"], "T")
        self.assertEqual(by_key["a"]["provider"], "anthropic")
        self.assertEqual(self.lib.labels()["a"]["tags"], ["x"])
        self.lib.upsert([make_row("a"), make_row("b")], 4.0)
        self.assertEqual({r["missing"] for r in self.lib.find()}, {0})

    def test_delete_removes_row_and_fts(self):
        self.lib.upsert([make_row("a", summary="zebra"), make_row("b", summary="zebra")], 1.0)
        self.lib.delete("a")
        self.assertEqual(self.keys(query="zebra"), ["b"])
        self.assertEqual(self.keys(), ["b"])
        with self.lib.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM library_fts").fetchone()[0], 1)

    def test_find_filters_agent_project_boundary_model_since(self):
        self.lib.upsert(
            [
                make_row("a", cwd="/a/b", updated_at=100),
                make_row("b", cwd="/a/b/c", tool="codex", model="gpt-5", updated_at=200),
                make_row("c", cwd="/a/bc", updated_at=300),
            ],
            1.0,
        )
        self.assertEqual(self.keys(agent="codex"), ["b"])
        self.assertEqual(self.keys(project="/a/b"), ["a", "b"])
        self.assertEqual(self.keys(project="/a/b/"), ["a", "b"])
        self.assertEqual(self.keys(model="GPT"), ["b"])
        self.assertEqual(self.keys(since=150), ["b", "c"])
        self.assertEqual([r["key"] for r in self.lib.find()], ["c", "b", "a"])
        self.assertEqual(len(self.lib.find(limit=1)), 1)

    def test_find_matches_text_columns_and_labels(self):
        self.lib.upsert([make_row("a", first_prompt="fix the flux capacitor")], 1.0)
        h = library.input_hash(self.lib.find()[0])
        self.lib.set_label(
            "a",
            h,
            {"title": "Hover", "topic": "delorean", "tags": ["time"], "summary": "s"},
            "f",
            2,
        )
        for word in ("capacitor", "hover", "delorean", "time", "nonexistent/proj"):
            self.assertEqual(self.keys(query=word), ["a"], word)
        self.assertEqual(self.keys(query="capacitor nothere"), [])
        self.assertEqual(self.keys(topic="delorean"), ["a"])

    def test_find_special_characters_never_raise(self):
        self.lib.upsert([make_row("a")], 1.0)
        for query in ('"', "a -b", "x:y", "*", "AND", "", 'say "hi', "(", "NEAR(a b)"):
            self.assertIsInstance(self.lib.find(query), list, query)

    def test_find_like_fallback_when_fts_missing(self):
        with mock.patch.object(library, "HAS_FTS", False):
            lib = Library(self.tmp / "nofts.sqlite")
            lib.upsert([make_row("a", summary="50% done_ok"), make_row("b")], 1.0)
            self.assertEqual([r["key"] for r in lib.find("50%")], ["a"])
            self.assertEqual([r["key"] for r in lib.find("done_ok")], ["a"])
            self.assertEqual([r["key"] for r in lib.find("x_y")], [])
            self.assertEqual(len(lib.find('"', limit=5)), 0)
            self.assertEqual(len(lib.find("")), 2)

    def test_topics_by_frequency(self):
        self.lib.upsert([make_row(k) for k in "abc"], 1.0)
        for key, topic in (("a", "x"), ("b", "y"), ("c", "y")):
            label = {"title": "T", "topic": topic, "tags": [], "summary": ""}
            self.lib.set_label(key, "h", label, "f", 2)
        self.assertEqual(self.lib.topics(), ["y", "x"])
        self.assertEqual(self.lib.topics(limit=1), ["y"])


class TestPending(LibraryCase):
    def test_subagent_rows_are_neither_labelled_nor_found(self):
        now = 10000.0
        self.lib.upsert(
            [
                make_row("main", updated_at=now - 3600),
                make_row("main:agent-a1", updated_at=now - 3600),
            ],
            now,
        )
        self.assertEqual([r["key"] for r in self.lib.pending(now, 10)], ["main"])
        self.assertEqual([r["key"] for r in self.lib.find()], ["main"])

    def test_pending_skips_unchanged_failed_empty_and_recent(self):
        now = 10000.0
        self.lib.upsert(
            [
                make_row("old", updated_at=now - 3600),
                make_row("older", updated_at=now - 7200),
                make_row("recent", updated_at=now - 60),
                make_row("empty", summary="", title="claude · empty", updated_at=now - 3600),
                make_row("prompt", summary="", first_prompt="p", updated_at=now - 3000),
            ],
            now,
        )
        self.assertEqual([r["key"] for r in self.lib.pending(now, 10)], ["prompt", "old", "older"])
        self.assertEqual(len(self.lib.pending(now, 2)), 2)
        rows = {r["key"]: r for r in self.lib.find()}
        label = {"title": "T", "topic": "t", "tags": [], "summary": "s"}
        self.lib.set_label("old", library.input_hash(rows["old"]), label, "f", now)
        self.lib.set_label("older", library.input_hash(rows["older"]), None, "f", now)
        self.assertEqual([r["key"] for r in self.lib.pending(now, 10)], ["prompt"])
        self.assertEqual(self.lib.labels().keys(), {"old"})
        # Changed input makes a labelled and a failed session due again.
        self.lib.upsert(
            [make_row("old", updated_at=now - 3600, summary="new"), make_row("older", summary="n")],
            now,
        )
        self.assertEqual(
            sorted(r["key"] for r in self.lib.pending(now, 10)), ["old", "older", "prompt"]
        )

    def test_pending_accepts_non_fallback_title_only_row(self):
        now = 10000.0
        named = make_row("named", summary="", title="Fix login", updated_at=now - 3600)
        fallback = make_row("fb", summary="", title="codex · 019a2b3c", updated_at=now - 3600)
        self.lib.upsert([named, fallback], now)
        self.assertEqual([r["key"] for r in self.lib.pending(now, 10)], ["named"])

    def test_pending_sql_matches_the_spaced_fallback_separator_only(self):
        now = 10000.0
        self.lib.upsert(
            [
                make_row("dot", summary="", title="Fix a·b parser", updated_at=now - 3600),
                make_row("fb", summary="", title="claude · abc", updated_at=now - 3600),
            ],
            now,
        )
        self.assertEqual([r["key"] for r in self.lib.pending(now, 10)], ["dot"])

    def test_budget_counter_per_day(self):
        self.assertEqual(self.lib.calls_today("2026-10-19"), 0)
        self.lib.count_call("2026-10-19")
        self.lib.count_call("2026-10-19")
        self.lib.count_call("2026-10-20")
        self.assertEqual(self.lib.calls_today("2026-10-19"), 2)
        self.assertEqual(self.lib.calls_today("2026-10-20"), 1)

    def test_state_file_is_private(self):
        self.assertEqual(self.lib.path.stat().st_mode & 0o777, 0o600)


class TestLabelEdges(LibraryCase):
    LABEL = {"title": "T", "topic": "t", "tags": ["x"], "summary": "s"}

    def test_failed_relabel_keeps_existing_label_visible(self):
        self.lib.upsert([make_row("a")], 1.0)
        self.lib.set_label("a", "h1", self.LABEL, "b", 2.0)
        self.lib.set_label("a", "h2", None, "b2", 3.0)
        self.assertEqual(self.lib.labels()["a"]["library_title"], "T")
        self.assertEqual(self.lib.topics(), ["t"])
        self.assertEqual(self.keys(topic="t"), ["a"])
        with self.lib.connect() as db:
            row = db.execute("SELECT label_hash, label_status, labeled_at FROM library").fetchone()
        self.assertEqual(tuple(row), ("h2", "ok", 3.0))

    def test_first_failure_is_recorded_as_failed(self):
        self.lib.upsert([make_row("a")], 1.0)
        self.lib.set_label("a", "h1", None, "b", 2.0)
        with self.lib.connect() as db:
            self.assertEqual(db.execute("SELECT label_status FROM library").fetchone()[0], "failed")

    def test_set_label_for_deleted_row_is_a_noop(self):
        self.lib.upsert([make_row("a")], 1.0)
        self.lib.delete("a")
        self.lib.set_label("a", "h", self.LABEL, "b", 2.0)
        self.lib.set_label("a", "h", None, "b", 2.0)
        self.assertEqual(self.lib.find(), [])
        self.assertEqual(self.lib.labels(), {})

    def test_upsert_resolves_projects_before_opening_the_write_transaction(self):
        self.lib.upsert([make_row("old")], 1.0)
        events = []
        real_connect = self.lib.connect

        def tracking_connect():
            events.append("connect")
            return real_connect()

        def tracking_resolve(cwd):
            events.append("resolve")
            return cwd

        with (
            mock.patch.object(self.lib, "connect", tracking_connect),
            mock.patch.object(library, "resolve_project", tracking_resolve),
        ):
            self.lib.upsert([make_row("new")], 2.0)
        self.assertEqual(events, ["connect", "resolve", "connect"])


if __name__ == "__main__":
    unittest.main()
