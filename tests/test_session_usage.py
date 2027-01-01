"""Usage contracts: no cache/stream/cumulative double counts or invented zeros."""

import datetime as dt
import importlib.util
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec("session_tower.usage"), "Usage adapter missing"
        )
        from session_tower import usage as session_usage

        self.usage = session_usage
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def test_old_days_become_local_days_without_a_rescan(self):
        path = self.home / "old.sqlite"
        with self.usage.UsageIndex(path) as index:
            index.put("k", "e", 1790000000, "m", dict.fromkeys(self.usage.FIELDS, 1))
            index.save("k", {"offset": 5})
            index.db.execute("UPDATE events SET day='2000-01-01'")
            index.db.execute("PRAGMA user_version=2")
        with self.usage.UsageIndex(path) as index:
            (day,) = index.db.execute("SELECT day FROM events").fetchone()
            self.assertEqual(index.state("k"), {"offset": 5})
        self.assertEqual(day, dt.date.fromtimestamp(1790000000).isoformat())

    def test_component_semantics_and_unknown_are_not_zero(self):
        cases = [
            (
                "claude",
                dict(
                    input_tokens=10,
                    output_tokens=20,
                    cache_read_input_tokens=70,
                    cache_creation_input_tokens=5,
                ),
                (10, 20, 105),
            ),
            (
                "codex",
                dict(
                    input_tokens=80,
                    output_tokens=20,
                    cached_input_tokens=70,
                    reasoning_output_tokens=12,
                    total_tokens=100,
                ),
                (10, 20, 100),
            ),
            (
                "pi",
                dict(input=10, output=20, cacheRead=70, cacheWrite=5, totalTokens=105),
                (10, 20, 105),
            ),
        ]
        for tool, raw, want in cases:
            with self.subTest(tool=tool):
                got = self.usage.normalize(tool, raw)
                self.assertEqual((got["input"], got["output"], got["total"]), want)
        self.assertIsNone(self.usage.normalize("claude", {})["total"])
        self.assertEqual(self.usage.normalize("codex", {"total_tokens": 0})["total"], 0)

    def claude(self, mid, output, at="2026-09-12T22:30:00Z", model="sonnet"):
        return dict(
            type="assistant",
            timestamp=at,
            requestId="req-" + mid,
            message=dict(
                id=mid,
                model=model,
                usage=dict(
                    input_tokens=10,
                    output_tokens=output,
                    cache_read_input_tokens=70,
                    cache_creation_input_tokens=0,
                ),
            ),
        )

    def write(self, path, items, mode="w"):
        with path.open(mode) as f:
            for item in items:
                f.write(json.dumps(item) + "\n")

    def test_enrich_counts_subagent_transcripts_after_native_sessions(self):
        from unittest import mock

        from session_tower import config

        main, child = self.home / "main.jsonl", self.home / "s" / "subagents" / "agent-a1.jsonl"
        child.parent.mkdir(parents=True)
        self.write(main, [self.claude("m1", 2)])
        self.write(child, [self.claude("c1", 3)])
        rows = [
            dict(
                key="child",
                tool="claude",
                source_path=str(child),
                updated_at=9,
                collection_source="Lore",
            ),
            dict(
                key="main",
                tool="claude",
                source_path=str(main),
                updated_at=1,
                collection_source="Claude history",
            ),
            dict(
                key="lore-only",
                tool="claude",
                source_path=str(main),
                updated_at=5,
                collection_source="Lore",
            ),
        ]
        with mock.patch.object(config, "CACHE", self.home):
            self.usage.enrich(rows, self.home)
        by_key = {r["key"]: r for r in rows}
        with self.usage.UsageIndex(self.home / "direct.sqlite") as index:
            index.scan_file("child", "claude", child)
            expected = index.summary("child")["total"]
        self.assertTrue(expected)
        self.assertEqual(by_key["child"]["usage"]["total"], expected)
        self.assertIn("usage", by_key["main"])
        self.assertNotIn("usage", by_key["lore-only"])  # only subagent transcripts, not all of Lore

    def test_request_blobs_are_not_unknown_assistant_events(self):
        path = self.home / "session.jsonl"
        blob = dict(type="api-request-blob", message=dict(role="assistant", content="[]"))
        self.write(path, [self.claude("m1", 2), blob])
        with self.usage.UsageIndex(self.home / "usage.sqlite") as index:
            index.scan_file("key", "claude", path)
            row = index.summary("key")
            self.assertEqual((row["requests"], row["missing_totals"]), (1, 0))
            self.assertIsNotNone(row["total"])

    def test_stream_duplicates_append_and_local_day(self):
        self.addCleanup(time.tzset)
        zone = patch.dict(os.environ, TZ="Europe/Berlin")
        zone.start()
        self.addCleanup(zone.stop)
        time.tzset()
        path = self.home / "session.jsonl"
        self.write(path, [self.claude("m1", 2), self.claude("m1", 20)])
        with self.usage.UsageIndex(self.home / "usage.sqlite") as index:
            index.scan_file("key", "claude", path)
            row = index.summary("key")
            self.assertEqual(row["total"], 100)
            self.assertEqual(row["series"][0]["day"], "2026-09-13")
            self.assertEqual(row["requests"], 1)
        self.write(path, [self.claude("m2", 5, model="opus")], "a")
        with self.usage.UsageIndex(self.home / "usage.sqlite") as index:
            index.scan_file("key", "claude", path)
            row = index.summary("key")
            self.assertEqual(row["total"], 185)
            self.assertEqual(row["models"], ["opus", "sonnet"])
            self.assertEqual(row["model"], "opus")
            self.assertTrue(row["complete"])
            index.scan_file("key", "claude", path)
            self.assertEqual(index.summary("key")["total"], 185)
        self.assertEqual((self.home / "usage.sqlite").stat().st_mode & 0o777, 0o600)

    def test_cumulative_codex_counts_are_deltas_with_model_changes(self):
        path = self.home / "codex.jsonl"

        def event(total, inp, out, cache, reason):
            return dict(
                type="event_msg",
                timestamp="2026-09-13T10:00:00Z",
                payload=dict(
                    type="token_count",
                    info=dict(
                        total_token_usage=dict(
                            input_tokens=inp,
                            output_tokens=out,
                            cached_input_tokens=cache,
                            reasoning_output_tokens=reason,
                            total_tokens=total,
                        )
                    ),
                ),
            )

        self.write(
            path,
            [
                dict(type="turn_context", payload=dict(model="astra")),
                event(100, 80, 20, 70, 12),
                event(100, 80, 20, 70, 12),
                dict(type="turn_context", payload=dict(model="luna")),
                event(150, 120, 30, 100, 18),
            ],
        )
        with self.usage.UsageIndex(self.home / "usage.sqlite") as index:
            index.scan_file("key", "codex", path)
            row = index.summary("key")
            self.assertEqual(row["total"], 150)
            self.assertEqual(row["input"], 20)
            self.assertEqual(row["output"], 30)
            self.assertEqual(row["requests"], 2)
            self.assertEqual(
                {r["model"]: r["total"] for r in row["series"]}, {"astra": 100, "luna": 50}
            )

    def test_budget_partial_line_and_truncation_never_claim_complete(self):
        path = self.home / "session.jsonl"
        first = json.dumps(self.claude("m1", 20)) + "\n"
        path.write_text(first + json.dumps(self.claude("m2", 5))[:30])
        with self.usage.UsageIndex(self.home / "usage.sqlite") as index:
            index.scan_file("key", "claude", path, budget=len(first.encode()))
            self.assertEqual(index.summary("key")["total"], 100)
            self.assertFalse(index.summary("key")["complete"])
            with path.open("a") as f:
                f.write(json.dumps(self.claude("m2", 5))[30:] + "\n")
            index.scan_file("key", "claude", path)
            self.assertEqual(index.summary("key")["total"], 185)
            self.write(path, [self.claude("new", 1)])
            index.scan_file("key", "claude", path)
            self.assertEqual(index.summary("key")["total"], 81)

    def test_missing_component_in_one_request_is_not_a_complete_sum(self):
        path = self.home / "session.jsonl"
        missing = self.claude("m2", 3)
        del missing["message"]["usage"]["cache_read_input_tokens"]
        self.write(path, [self.claude("m1", 20), missing])
        with self.usage.UsageIndex(self.home / "usage.sqlite") as index:
            index.scan_file("key", "claude", path)
            row = index.summary("key")
            self.assertFalse(row["complete"])
            self.assertIsNone(row["cache_read"])
            self.assertEqual(row["missing_totals"], 1)
            self.assertIsNone(row["series"][0]["cache_read"])
            self.assertIsNone(row["series"][0]["total"])

    def test_unmetered_assistant_is_incomplete_until_stream_update_arrives(self):
        path = self.home / "session.jsonl"
        unmetered = dict(
            type="assistant",
            timestamp="2026-09-13T10:00:00Z",
            requestId="req-m2",
            message=dict(id="m2", model="sonnet"),
        )
        self.write(path, [self.claude("m1", 20), unmetered])
        with self.usage.UsageIndex(self.home / "usage.sqlite") as index:
            index.scan_file("key", "claude", path)
            row = index.summary("key")
            self.assertFalse(row["complete"])
            self.assertEqual(row["missing_totals"], 1)
            self.assertEqual(row["requests"], 2)
            unmetered["message"]["usage"] = dict(
                input_tokens=10,
                output_tokens=3,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            )
            path.write_text(
                "\n".join(json.dumps(item) for item in [self.claude("m1", 20), unmetered]) + "\n"
            )
            index.scan_file("key", "claude", path)
            row = index.summary("key")
            self.assertTrue(row["complete"])
            self.assertEqual(row["missing_totals"], 0)
            self.assertEqual(row["requests"], 2)

    def test_reconcile_partial_events_preserves_positive_components_over_zero_aggregate(self):
        indexed = dict(
            input=30,
            output=10,
            cache_read=None,
            cache_write=0,
            reasoning=0,
            total=None,
        )
        native = dict(
            input=0,
            output=0,
            cache_read=0,
            cache_write=0,
            reasoning=0,
            total=0,
        )
        selected, source = self.usage.reconcile_native(indexed, native)
        self.assertEqual(selected["input"], 30)
        self.assertIsNone(selected["total"])
        self.assertEqual(source, "native + indexed observations")
        smaller = dict(native, input=10, output=10, total=20)
        selected, _ = self.usage.reconcile_native(indexed, smaller)
        self.assertEqual(selected["input"], 30)
        self.assertIsNone(selected["cache_read"])
        self.assertIsNone(selected["total"])

    def test_native_codex_model_and_total_survive_incomplete_event_backfill(self):
        from session_tower.sources import codex_sessions

        path = self.home / "state.sqlite"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.execute(
            "CREATE TABLE threads(id,cwd,title,name,updated_at,rollout_path,source,archived,"
            "model,tokens_used,reasoning_effort)"
        )
        db.execute(
            "INSERT INTO threads VALUES ('abc','/repo','title',NULL,1,'/missing.jsonl','cli',0,"
            "'astra',900,'xhigh')"
        )
        db.commit()
        row = codex_sessions(path, "laptop")[0]
        self.assertEqual(row.get("model"), "astra")
        self.assertEqual(row.get("native_tokens"), 900)


if __name__ == "__main__":
    unittest.main()
