import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class LaunchGuardTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        shutil.copy2(REPO_ROOT / "launch.sh", self.dir / "launch.sh")
        self.log = self.dir / "startup_error.log"

    def _install_fake_venv(self, probe_rc):
        bindir = self.dir / "venv" / "bin"
        bindir.mkdir(parents=True)
        python = bindir / "python3"
        python.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "-c" ]; then exit %d; fi\n'
            'echo "engine started" > "%s"\n' % (probe_rc, self.dir / "started.marker")
        )
        python.chmod(python.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def _run_launch(self):
        return subprocess.run(
            ["bash", str(self.dir / "launch.sh")],
            capture_output=True,
            text=True,
        )

    def test_outdated_venv_exits_with_setup_hint(self):
        self._install_fake_venv(probe_rc=1)
        result = self._run_launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.dir / "started.marker").exists())
        self.assertIn("./setup.sh", self.log.read_text())

    def test_missing_venv_exits_with_setup_hint(self):
        result = self._run_launch()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.dir / "started.marker").exists())
        self.assertIn("./setup.sh", self.log.read_text())

    def test_working_venv_starts_engine(self):
        self._install_fake_venv(probe_rc=0)
        result = self._run_launch()
        self.assertEqual(result.returncode, 0)
        self.assertTrue((self.dir / "started.marker").exists())


if __name__ == "__main__":
    unittest.main()
