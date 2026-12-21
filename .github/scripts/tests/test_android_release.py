"""Run the Android packaging step with a synthetic Flutter executable."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


GITHUB = Path(__file__).resolve().parents[2]


class AndroidRelease(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Android CI ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "pubspec.lock").write_text("locked")
        workflow = yaml.safe_load((GITHUB / "workflows/android.yaml").read_text())
        self.step = next(s["run"] for s in workflow["jobs"]["build"]["steps"]
                         if s.get("name") == "Build AppFlowy")
        flutter = self.root / "flutter"
        flutter.write_text("""#!/bin/bash
set -eu
[[ "$1" == build && "$*" == *"--target-platform android-arm64"* && "$*" == *"--release"* ]]
echo "$2" >> calls
if [[ "$*" == *"--no-pub"* ]]; then
    echo 'GeneratedPluginRegistrant.java: error: package dev.flutter.plugins.integration_test does not exist' >&2
    exit 1
fi
if [[ -f change-lock ]]; then echo changed > pubspec.lock; fi
echo 'private client value ::error::untrusted output' >&2
if [[ "$2" == "$FAIL_FORMAT" ]]; then
    if [[ -f recover ]]; then exit 0; fi
    if [[ "$RECOVER" == 1 ]]; then touch recover; fi
    echo "$FAIL_LOG" >&2
    exit 1
fi
""")
        flutter.chmod(0o755)

    def build(self, kind, fail="", log="", recover=False):
        env = dict(os.environ, GITHUB_WORKSPACE=str(GITHUB.parent), RUNNER_TEMP=str(self.root),
                   PATH=str(self.root) + os.pathsep + os.environ["PATH"], BUILD_VERSION="1.2.3",
                   BUILD_NUMBER="1", BUILD_TYPE=kind, FAIL_FORMAT=fail, FAIL_LOG=log,
                   RECOVER="1" if recover else "0")
        result = subprocess.run(["bash", "-eo", "pipefail", "-c", self.step], cwd=self.root,
                                env=env, capture_output=True, text=True)
        self.assertNotIn("private", result.stdout + result.stderr)
        calls = self.root / "calls"
        return result, calls.read_text().splitlines() if calls.exists() else []

    def test_both_formats(self):
        # pub get alone registers development plugins. Release builds must
        # regenerate the Java registrant to match the Gradle classpath.
        result, calls = self.build("both")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["apk", "appbundle"])

    def test_dependency_change_during_build_stops_packaging(self):
        (self.root / "change-lock").touch()
        result, calls = self.build("both")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pubspec.lock", result.stdout + result.stderr)
        self.assertEqual(calls, ["apk"])

    def test_report_failed_format_and_task_without_raw_log(self):
        result, calls = self.build("both", "appbundle", "Execution failed for task ':app:signReleaseBundle'.")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["apk", "appbundle"])
        self.assertIn("appbundle", result.stdout + result.stderr)
        self.assertIn("signReleaseBundle", result.stdout + result.stderr)

    def test_failing_apk_stops_before_bundle_and_rejects_arbitrary_log_text(self):
        result, calls = self.build("both", "apk", "Execution failed for task ':app:privateValue'.")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["apk"])
        self.assertIn("apk", result.stdout + result.stderr)

    def test_retry_is_bounded_to_the_failed_format(self):
        result, calls = self.build("both", "appbundle", "java.net.SocketTimeoutException: Read timed out")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["apk", "appbundle", "appbundle"])

    def test_single_package_recovers_after_a_transient_download_error(self):
        result, calls = self.build("apk", "apk", "Received status code 503", recover=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["apk", "apk"])

    def test_invalid_format_cannot_be_passed_to_flutter(self):
        result, calls = self.build("invalid")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
