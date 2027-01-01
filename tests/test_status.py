"""Live status of every session and `wait-idle` (synthetic registry, transcripts and /proc)."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from session_tower import status

NOW = 1_800_000_000
SID = "11111111-1111-4111-8111-111111111111"


def iso(at):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at))


def tool(name, at, **args):
    block = dict(type="tool_use", name=name, input=args)
    return dict(type="assistant", timestamp=iso(at), message=dict(content=[block]))


def text(at, **extra):
    block = dict(type="text", text="fine")
    return dict(type="assistant", timestamp=iso(at), message=dict(content=[block]), **extra)


class StatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.proc = Path(tmp.name) / "home", Path(tmp.name) / "proc"
        (self.home / ".claude/sessions").mkdir(parents=True)
        (self.home / ".claude/projects/p").mkdir(parents=True)
        self.proc.mkdir()

    def process(self, pid, *argv, ppid=1, start="77"):
        path = self.proc / str(pid)
        (path / "fd").mkdir(parents=True)
        fields = ["S", str(ppid), *["0"] * 17, start]
        (path / "stat").write_text(f"{pid} (x y) {' '.join(fields)}")
        (path / "cmdline").write_text("\0".join(argv) + "\0")
        os.symlink("/", path / "cwd")

    def session(self, pid, state="idle", sid=SID, records=(), **extra):
        self.process(pid, "/opt/claude")
        data = dict(pid=pid, sessionId=sid, status=state, procStart="77", name="n", **extra)
        (self.home / f".claude/sessions/{pid}.json").write_text(json.dumps(data))
        if records:
            lines = "\n".join(json.dumps(r, separators=(",", ":")) for r in records)
            (self.home / f".claude/projects/p/{sid}.jsonl").write_text(lines + "\n")

    def probe(self, **kw):
        rows = status.probe(self.home, self.proc, now=NOW, **kw)
        return {r["pid"]: r for r in rows}

    def one(self, *args, **kw):
        self.session(5, *args, **kw)
        return self.probe()[5]["status"]

    def test_registry_states(self):
        for pid, state, want in (
            (5, "busy", "busy"),
            (6, "shell", "shell"),
            (7, "waiting", "waiting"),
            (8, "idle", "idle"),
            (9, "new-state", "unknown"),
        ):
            self.session(pid, state, sid=f"{SID[:-1]}{pid}")
            self.assertEqual(self.probe()[pid]["status"], want)

    def test_idle_after_an_api_error_is_stuck_until_a_later_answer(self):
        failed = text(NOW - 50, isApiErrorMessage=True, error="rate_limit")
        self.assertEqual(self.one(records=[text(NOW - 90), failed]), "error")
        self.assertEqual(self.probe()[5]["detail"], "rate_limit")
        path = self.home / f".claude/projects/p/{SID}.jsonl"
        with path.open("a") as handle:
            handle.write(json.dumps(text(NOW - 10), separators=(",", ":")) + "\n")
            handle.write('{"type":"assistant","message":{"con')  # an append in flight
        self.assertEqual(self.probe()[5]["status"], "idle")

    def test_pending_wakeup_counts_as_working(self):
        wake = tool("ScheduleWakeup", NOW - 600, delaySeconds=1200)
        self.assertEqual(self.one(records=[wake, text(NOW - 599)]), "wakeup")

    def test_due_stopped_or_orphaned_wakeups_do_not_count(self):
        due = tool("ScheduleWakeup", NOW - 2000, delaySeconds=1200)
        stopped = tool("ScheduleWakeup", NOW - 5, stop=True)
        pending = tool("ScheduleWakeup", NOW - 600, delaySeconds=1200)
        for pid, records, extra in (
            (5, [due], {}),
            (6, [pending, stopped], {}),
            (7, [pending], dict(startedAt=(NOW - 60) * 1000)),  # resumed later: the timer is gone
        ):
            self.session(pid, sid=f"{SID[:-1]}{pid}", records=records, **extra)
            self.assertEqual(self.probe()[pid]["status"], "idle", pid)

    def test_recurring_cron_counts_until_it_is_deleted(self):
        def call(use, name, answer, failed=False, **args):
            asked = tool(name, NOW - 60, **args)
            asked["message"]["content"][0]["id"] = use
            block = dict(type="tool_result", tool_use_id=use, is_error=failed)
            reply = dict(type="user", timestamp=iso(NOW - 59), toolUseResult=answer)
            return [asked, dict(reply, message=dict(content=[block]))]

        a = call("t1", "CronCreate", dict(id="a"), cron="*/5 * * * *")
        b = call("t2", "CronCreate", dict(id="b"), cron="*/9 * * * *")
        denied = call("t3", "CronCreate", "Error: denied", failed=True, cron="* * * * *")
        gone_a = call("t4", "CronDelete", dict(id="a"), id="a")
        gone_b = call("t5", "CronDelete", dict(id="b"), id="b")
        for pid, records, want in (
            (5, a, "wakeup"),
            (6, denied, "idle"),
            (7, a + b + gone_a, "wakeup"),
            (8, a + b + gone_a + gone_b, "idle"),
        ):
            self.session(pid, sid=f"{SID[:-1]}{pid}", records=records)
            self.assertEqual(self.probe()[pid]["status"], want, pid)

    def test_a_registered_headless_run_between_turns_is_busy(self):
        self.session(5)
        (self.proc / "5/cmdline").write_text("/opt/claude\0-p\0")
        self.assertEqual(self.probe()[5]["status"], "busy")

    def test_dead_and_reused_pids_are_skipped_and_a_torn_file_is_unknown(self):
        self.session(5, "busy")
        (self.proc / "5/stat").write_text(f"5 (x) S 1 {'0 ' * 17}99")
        (self.home / ".claude/sessions/6.json").write_text(json.dumps(dict(status="busy")))
        self.process(7, "/opt/other")
        (self.home / ".claude/sessions/7.json").write_text('{"pid": 7, "sta')
        rows = self.probe()
        self.assertNotIn(6, rows)
        self.assertEqual(rows[7]["status"], "unknown")
        self.assertEqual(rows[5]["status"], "unknown")  # a claude process, but not that session

    def test_processes_without_a_registry_entry(self):
        self.process(5, "/opt/claude", "-p", "--bare")
        self.process(6, "/opt/omp")
        self.process(7, "/opt/codex", "exec", "x")
        states = {pid: r["status"] for pid, r in self.probe().items()}
        self.assertEqual(states, {5: "busy", 6: "unknown", 7: "busy"})

    def test_interactive_codex_uses_its_last_turn(self):
        folder = self.home / ".codex/sessions/2026/12/24"
        folder.mkdir(parents=True)
        rollout = folder / f"rollout-x-{SID}.jsonl"
        self.process(5, "/opt/codex", "resume", SID)
        for kind, want in (("task_started", "busy"), ("task_complete", "idle")):
            with rollout.open("a") as handle:
                handle.write(json.dumps(dict(type="event_msg", payload=dict(type=kind))) + "\n")
            self.assertEqual(self.probe()[5]["status"], want)
        rollout.unlink()
        rollout.mkdir()  # unreadable: the live session must stay in the list
        self.assertEqual(self.probe()[5]["status"], "unknown")

    def test_exclude_and_jobs(self):
        self.session(5, "busy")
        self.process(6, "/usr/bin/git", "push", "--token", "hunter2")
        rows = self.probe(exclude={SID}, jobs=r"\S*git push")
        self.assertTrue(rows[5]["excluded"])
        self.assertEqual((rows[6]["status"], rows[6]["name"]), ("job", "git"))
        data, code = status.summary(list(rows.values()))
        self.assertEqual((code, data["counts"]["working"]), (status.WORKING, 1))
        self.assertNotIn("hunter2", status.render(data))

    def test_the_asking_session_is_an_ancestor(self):
        self.process(5, "claude", ppid=1)
        self.process(6, "bash", ppid=5)
        self.process(7, "python3", ppid=6)
        self.assertEqual(status.ancestors(self.proc, 7), {5, 6, 7})

    def test_summary_codes(self):
        def code(*groups):
            return status.summary([dict(group=g) for g in groups])[1]

        self.assertEqual(code(), 0)
        self.assertEqual(code("finished"), 0)
        self.assertEqual(code("finished", "stuck"), 3)
        self.assertEqual(code("stuck", "working"), 4)

    def wait(self, codes, **kw):
        clock, codes = [0], iter(codes)
        options = dict(quiet=30, stuck=60, timeout=0, interval=10) | kw

        def sleep(seconds):
            clock[0] += seconds

        data, code = status.wait_idle(
            lambda: ({}, next(codes)), clock=lambda: clock[0], sleep=sleep, **options
        )
        return code, clock[0], data

    def test_wait_restarts_the_quiet_time_when_work_comes_back(self):
        self.assertEqual(self.wait([4, 0, 0, 4, 0, 0, 0, 0])[:2], (0, 70))

    def test_wait_gives_up_on_stuck_sessions_and_on_timeout(self):
        self.assertEqual(self.wait([3] * 9)[:2], (3, 60))
        code, seconds, data = self.wait([4] * 9, timeout=20)
        self.assertEqual((code, seconds, data["timed_out"]), (4, 20, True))


if __name__ == "__main__":
    unittest.main()
