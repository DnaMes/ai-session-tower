"""install.sh never replaces a file that is not ours."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class InstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.cli = self.home / ".local/bin/session-tower"
        self.units = self.home / ".config/systemd/user"
        stubs = self.home / "stubs"
        stubs.mkdir()
        (stubs / "systemctl").write_text("#!/bin/sh\nexit 0\n")
        (stubs / "systemctl").chmod(0o755)
        self.env = dict(HOME=str(self.home), PATH=f"{stubs}:{os.environ['PATH']}")

    def install(self, *args):
        return subprocess.run(
            ["bash", str(ROOT / "install.sh"), *args], env=self.env, capture_output=True, text=True
        )

    def test_repeated_install_works_and_keeps_edited_units(self):
        self.assertEqual(self.install("--service").returncode, 0)
        unit = self.units / "session-tower.service"
        unit.write_text(unit.read_text() + "# mine\n")
        self.assertEqual(self.install("--service").returncode, 0)
        done = self.install("--service")  # must not overwrite the backup of the run before
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(unit.read_text(), (ROOT / "systemd/session-tower.service").read_text())
        self.assertIn("# mine", (self.units / "session-tower.service.~1~").read_text())
        self.assertEqual(self.cli.resolve(), ROOT / "bin/session-tower")

    def test_foreign_program_is_refused(self):
        self.cli.parent.mkdir(parents=True)
        self.cli.write_text("somebody else")
        self.assertEqual(self.install().returncode, 1)
        self.assertEqual(self.cli.read_text(), "somebody else")

    def test_foreign_or_linked_unit_is_refused_before_anything_is_written(self):
        self.units.mkdir(parents=True)
        unit = self.units / "session-tower.service"
        other = self.home / "other.service"
        other.write_text("[Service]\nExecStart=/bin/true\n")
        unit.write_text(other.read_text())
        self.assertEqual(self.install("--service").returncode, 1)
        unit.unlink()
        unit.symlink_to(other)
        self.assertEqual(self.install("--service").returncode, 1)
        self.assertIn("/bin/true", other.read_text())
        self.assertFalse(self.cli.exists())


if __name__ == "__main__":
    unittest.main()
