"""Check that a desktop app that closes itself is never registered with Shorebird."""

from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import yaml

GITHUB = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(GITHUB / "scripts"))
import start_check


APPS = {
    "macos": "universal/AppFlowy.app/Contents/MacOS/AppFlowy",
    "windows": "AppFlowy/AppFlowy.exe",
}


def python(code):
    return [sys.executable, "-I", "-c", code]


class StartCheck(unittest.TestCase):
    def test_an_app_that_closes_itself_fails_even_without_an_error(self):
        for code in (0, 3):
            with self.subTest(code=code):
                with self.assertRaisesRegex(SystemExit, f"closed by itself with exit code {code}"):
                    start_check.check(python(f"raise SystemExit({code})"))

    def test_an_app_that_stays_open_passes_and_is_ended(self):
        started = time.monotonic()
        with redirect_stdout(io.StringIO()) as output:
            start_check.check(python("import time; time.sleep(120)"), seconds=1)
        self.assertLess(time.monotonic() - started, 60)
        self.assertIn("still open after 1 seconds", output.getvalue())

    def test_a_release_starts_its_packaged_app_before_it_waits_to_register(self):
        for platform, app in APPS.items():
            with self.subTest(platform=platform), tempfile.TemporaryDirectory(prefix="Start check ") as temp:
                workflow = yaml.safe_load((GITHUB / "workflows" / f"{platform}.yaml").read_text())
                (job,) = workflow["jobs"].values()
                *_, start, wait, _ = job["steps"]
                self.assertEqual(start["if"], wait["if"])
                self.assertNotIn("continue-on-error", start)
                executable = Path(temp) / app
                executable.parent.mkdir(parents=True)
                executable.write_text('#!/bin/sh\ntouch "$0.started"\n')
                executable.chmod(0o755)
                command = start["run"].replace("$env:", "$").replace("\\", "/")
                result = subprocess.run(["bash", "-eo", "pipefail", "-c", command], cwd=GITHUB.parent,
                                        env=dict(os.environ, MACOS_APP_RELEASE_PATH=temp, WINDOWS_APP_RELEASE_PATH=temp),
                                        capture_output=True, text=True, timeout=60)
                self.assertTrue(Path(f"{executable}.started").exists(), result.stderr)
                self.assertEqual(result.returncode, 1)
                self.assertIn("closed by itself", result.stderr)


if __name__ == "__main__":
    unittest.main()
