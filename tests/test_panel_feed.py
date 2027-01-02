"""What the panel reads: lean list, change stamp, stale threshold, subagent meta, delegations."""

import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from session_tower import delegations, sources
from session_tower import overview as session_overview
from session_tower.overview import (
    POLL_SECONDS,
    STALE_SECONDS,
    LEAN_DROP,
    LEAN_USAGE_DROP,
    Notes,
    merge_rows,
    snapshot,
)
from session_tower.sources import record

PANEL = Path(__file__).resolve().parents[1] / "frontends/omarchy/Panel.qml"


def host_snapshot(host, rows, age=0):
    return dict(host=host, rows=rows, sources=[], updated_at=time.time() - age)


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.notes = Notes(self.home / "overview.sqlite")

    def heavy_row(self):
        row = record("laptop", "claude", "abc", "/repo", "Main")
        row.update(
            first_prompt="long prompt " * 50,
            source_path="/x/abc.jsonl",
            pid=1,
            signal="process",
            usage=dict(total=5, model="m", series=[dict(day="2026-11-15", total=5)]),
        )
        return row

    def test_stale_threshold_stays_above_the_poll_interval(self):
        self.assertGreater(STALE_SECONDS, POLL_SECONDS)

    def test_a_host_between_two_collector_cycles_is_not_stale(self):
        row = record("laptop", "claude", "abc", "/repo", "Main")
        self.notes.save(host_snapshot("laptop", [row], age=POLL_SECONDS + 10))
        with patch("session_tower.overview.RESEARCH_CACHE", self.home / "none.json"):
            result = snapshot(self.notes)
        self.assertNotIn("stale", result["hosts"][0])
        self.assertNotIn("stale", result["rows"][0])

    def test_lean_drops_unread_fields_but_keeps_stats_fed_by_the_series(self):
        self.notes.save(host_snapshot("laptop", [self.heavy_row()]))
        with patch("session_tower.overview.RESEARCH_CACHE", self.home / "none.json"):
            full, lean = snapshot(self.notes), snapshot(self.notes, lean=True)
        self.assertIn("first_prompt", full["rows"][0])
        for field in LEAN_DROP:
            self.assertNotIn(field, lean["rows"][0])
        for field in LEAN_USAGE_DROP:
            self.assertNotIn(field, lean["rows"][0]["usage"])
        self.assertEqual(lean["rows"][0]["usage"]["total"], 5)
        self.assertEqual(lean["usage_stats"], full["usage_stats"])
        self.assertLess(len(json.dumps(lean)), len(json.dumps(full)))

    def test_stamp_changes_with_data_and_annotations_only(self):
        self.notes.save(host_snapshot("laptop", [self.heavy_row()]))
        first = self.notes.stamp()
        self.assertEqual(first, self.notes.stamp())
        row = record("laptop", "claude", "abc", "/repo", "Main")
        self.notes.annotate(row, task="open")
        second = self.notes.stamp()
        self.assertNotEqual(first, second)
        self.notes.save(host_snapshot("laptop", [self.heavy_row()], age=-5))
        self.assertNotEqual(second, self.notes.stamp())

    def test_stamp_follows_the_research_cache_and_the_day(self):
        self.notes.save(host_snapshot("laptop", [self.heavy_row()]))
        cache = self.home / "research.json"
        with patch("session_tower.overview.RESEARCH_CACHE", cache):
            absent = self.notes.stamp()
            cache.write_text("{}")
            written = self.notes.stamp()
            cache.write_text('{"repos": []}')
            changed = self.notes.stamp()
            with patch(
                "session_tower.overview.session_usage.calendar",
                return_value={"today": "2030-01-01"},
            ):
                next_day = self.notes.stamp()
        self.assertEqual(len({absent, written, changed, next_day}), 4)

    def test_stamp_changes_when_a_host_turns_stale(self):
        stamp_at = []
        self.notes.save(host_snapshot("laptop", [self.heavy_row()], age=STALE_SECONDS - 5))
        stamp_at.append(self.notes.stamp())
        with patch("session_tower.overview.time.time", return_value=time.time() + 30):
            stamp_at.append(self.notes.stamp())
        self.assertNotEqual(*stamp_at)

    def test_snapshot_carries_the_stamp_it_was_taken_under(self):
        self.notes.save(host_snapshot("laptop", [self.heavy_row()]))
        with patch("session_tower.overview.RESEARCH_CACHE", self.home / "none.json"):
            self.assertEqual(snapshot(self.notes)["stamp"], self.notes.stamp())

    def test_list_prints_unchanged_for_a_matching_stamp(self):
        self.notes.save(host_snapshot("laptop", [self.heavy_row()]))
        with patch("session_tower.overview.RESEARCH_CACHE", self.home / "none.json"):
            stamp = self.notes.stamp()
        import contextlib
        import io

        def run(*args):
            out = io.StringIO()
            with (
                patch("session_tower.overview.Notes", return_value=self.notes),
                patch("sys.argv", ["session-tower", "list", *args]),
                contextlib.redirect_stdout(out),
                patch("session_tower.overview.RESEARCH_CACHE", self.home / "none.json"),
            ):
                session_overview.main()
            return json.loads(out.getvalue())

        self.assertEqual(run("--unless-stamp", stamp)["unchanged"], True)
        self.assertIn("rows", run("--unless-stamp", "other"))
        self.assertIn("rows", run("--lean"))

    def test_subagent_meta_moves_from_parent_to_children(self):
        parent = record("laptop", "claude", "abc", "/repo", "Main")
        parent["subagent_meta"] = {
            "a1": dict(agent_type="git-ops", agent_description="Commit it", agent_model="haiku"),
            "b2": dict(agent_type="git-ops", agent_description="Push it"),
            "c3": dict(agent_type="Explore", agent_description="Find it"),
        }
        kids = [
            record("laptop", "claude", f"abc:agent-{h}", "/repo", f"[subagent agent-{h}]")
            for h in ("a1", "b2", "c3", "d4")
        ]
        rows = {r["id"]: r for r in merge_rows([parent, *kids])}
        self.assertEqual(rows["abc:agent-a1"]["title"], "Commit it")
        self.assertEqual(rows["abc:agent-a1"]["agent_type"], "git-ops")
        self.assertEqual(rows["abc:agent-a1"]["agent_model"], "haiku")
        self.assertEqual(rows["abc:agent-d4"]["title"], "[subagent agent-d4]")  # no meta file
        self.assertEqual(
            list(rows["abc"]["subagent_types"].items()), [("git-ops", 2), ("?", 1), ("Explore", 1)]
        )
        self.assertNotIn("subagent_meta", rows["abc"])

    def test_meta_files_give_type_description_and_model(self):
        folder = self.home / "abc/subagents"
        folder.mkdir(parents=True)
        (self.home / "abc.jsonl").write_text("{}\n")
        (folder / "agent-a1.jsonl").write_text("{}\n")
        (folder / "agent-a1.meta.json").write_text(
            json.dumps(
                dict(agentType="Explore", description="Find the widget", pickedEffortModel="fable")
            )
        )
        (folder / "agent-b2.jsonl").write_text("{}\n")  # no meta file at all
        (folder / "agent-c3.jsonl").write_text("{}\n")
        (folder / "agent-c3.meta.json").write_text("not json")
        row = dict(
            tool="claude", source_path=str(self.home / "abc.jsonl"), subagent_meta={"stale": {}}
        )
        meta = sources.with_subagent_counts([row])[0]["subagent_meta"]
        self.assertEqual(
            meta,
            {
                "a1": dict(
                    agent_type="Explore", agent_description="Find the widget", agent_model="fable"
                )
            },
        )

    def test_delegations_join_by_claude_session_and_skip_probes(self):
        lines = [
            dict(
                claude_session="s1",
                backend="pinned codex:gpt-6.1-terra",
                model="gpt-6.1-terra",
                lane="build",
                role="cheap-build",
                duration_seconds=10,
                success=True,
                total_tokens=100,
            ),
            dict(
                claude_session="s1",
                backend="pinned codex:gpt-6.1-terra",
                model="gpt-6.1-terra",
                lane="build",
                role="cheap-build",
                duration_seconds=5,
                success=False,
                total_tokens=None,
            ),
            dict(
                claude_session="s1",
                backend="pinned agy:gemini",
                model="gemini",
                lane="explore",
                duration_seconds=3,
                success=True,
            ),
            dict(claude_session="s1", probe=True, backend="x", duration_seconds=99),
            dict(claude_session="", backend="y"),
            dict(claude_session=None, backend="z"),
        ]
        log = self.home / "usage.jsonl"
        log.write_text(
            "\n".join(json.dumps(x, separators=(",", ":")) for x in lines) + "\nnot json\n"
        )
        found = delegations.load(log)
        self.assertEqual(list(found), ["s1"])
        s1 = found["s1"]
        self.assertEqual((s1["runs"], s1["failed"], s1["seconds"]), (3, 1, 18))
        self.assertEqual(
            s1["backends"][0],
            dict(
                backend="codex:gpt-6.1-terra",
                model="gpt-6.1-terra",
                lane="build",
                role="cheap-build",
                runs=2,
                tokens=100,
            ),
        )
        rows = delegations.attach(
            [dict(tool="claude", id="s1"), dict(tool="codex", id="s1")], found
        )
        self.assertIn("delegations", rows[0])
        self.assertNotIn("delegations", rows[1])

    def test_refresh_attaches_delegations_from_the_configured_log(self):
        log = self.home / "usage.jsonl"
        log.write_text(
            json.dumps(dict(claude_session="abc", backend="pinned pi:x", model="m", success=True))
            + "\n"
        )
        data = host_snapshot("laptop", [record("laptop", "claude", "abc", "/repo", "Main")])
        data["rows"][0]["tool"] = "claude"
        with (
            patch("session_tower.overview.sources.collect", return_value=data),
            patch("session_tower.overview.config.DELEGATE_LOG", str(log)),
        ):
            session_overview.refresh(self.notes)
        saved = self.notes.cached()["laptop"]["rows"][0]
        self.assertEqual(saved["delegations"]["runs"], 1)

    def test_delegations_are_off_without_a_log(self):
        self.assertEqual(delegations.load(None), {})
        self.assertEqual(delegations.load(self.home / "missing.jsonl"), {})

    def test_every_row_field_the_panel_reads_survives_lean(self):
        """A field dropped by --lean must never be one Panel.qml reads."""
        source = PANEL.read_text()
        read = set(re.findall(r"(?:modelData|\br|\bx|\bc|\be)\.([a-z_]+)", source))
        self.assertFalse(read & set(LEAN_DROP), read & set(LEAN_DROP))
        self.assertNotIn("usage.series", source)

    def test_brief_keeps_running_and_recent_rows_and_counts_everything(self):
        now = time.time()
        rows = []
        for sid, age, extra in (
            ("recent", 60, {}),
            ("live", 9 * 86400, dict(live=True)),
            ("old", 9 * 86400, {}),
        ):
            row = record("laptop", "claude", sid, "/repo", sid)
            row.update(updated_at=now - age, **extra)
            rows.append(row)
        self.notes.save(host_snapshot("laptop", rows))
        self.notes.annotate(rows[2], task="open")
        with patch("session_tower.overview.RESEARCH_CACHE", self.home / "none.json"):
            full, brief = snapshot(self.notes, lean=True), snapshot(self.notes, brief=True)
        self.assertEqual(len(full["rows"]), 3)
        self.assertEqual({r["id"] for r in brief["rows"]}, {"recent", "live"})
        for name in ("stamp", "live_count", "open_count", "settings", "local_host"):
            self.assertEqual(brief[name], full[name], name)
        self.assertEqual(brief["open_count"], 1)
        self.assertNotIn("usage_scopes", brief)
        by_id = {r["id"]: r for r in full["rows"]}
        for row in brief["rows"]:
            self.assertEqual(row, by_id[row["id"]])

    def test_panel_keys_act_on_visible_sessions_only(self):
        source = PANEL.read_text()
        keys = source[source.index("onDeleteRequested:") : source.index("// ---- Preview of the")]
        self.assertNotIn("root.selected)", keys)
        self.assertIn("var r = target", source[source.index("function requestDelete") :][:60])


if __name__ == "__main__":
    unittest.main()
