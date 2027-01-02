"""Helper programs: bounded output, bounded time, no children left behind."""

import subprocess
import sys
import time
import unittest

from session_tower import process


class RunTests(unittest.TestCase):
    def python(self, code, **kwargs):
        return process.run([sys.executable, "-c", code], **{"timeout": 10, **kwargs})

    def test_input_output_and_exit_code(self):
        done = self.python("import sys; print(sys.stdin.read().upper()); sys.exit(3)", input="hä")
        self.assertEqual((done.returncode, done.stdout), (3, "HÄ\n"))
        with self.assertRaises(subprocess.CalledProcessError):
            self.python("raise SystemExit(1)", check=True)

    def test_endless_output_is_stopped_at_the_limit(self):
        start = time.monotonic()
        with self.assertRaises(process.OutputTooLarge):
            process.run(["yes"], timeout=30, limit=100_000)
        self.assertLess(time.monotonic() - start, 5)

    def test_endless_error_output_is_dropped(self):
        code = "import sys\nfor _ in range(300): sys.stderr.write('x' * 100_000)\nprint('ok')"
        self.assertEqual(self.python(code).stdout, "ok\n")

    def test_timeout_also_ends_a_child_that_holds_the_output_open(self):
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            process.run(["sh", "-c", "sleep 30 & echo started"], timeout=0.5)
        self.assertLess(time.monotonic() - start, 5)

    def test_timeout_also_ends_a_child_that_holds_only_the_input_open(self):
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            process.run(
                ["sh", "-c", "exec 3<&0; sleep 30 <&3 >/dev/null & exit 0"],
                input="x" * 1_000_000,
                timeout=0.5,
            )
        self.assertLess(time.monotonic() - start, 5)

    def test_input_nobody_reads_does_not_block(self):
        self.assertEqual(process.run(["true"], input="x" * 1_000_000, timeout=10).returncode, 0)


if __name__ == "__main__":
    unittest.main()
