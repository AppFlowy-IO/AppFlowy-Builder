"""Check Windows Pub checkout paths without downloading the plugin repository."""

import os
from pathlib import Path, PureWindowsPath
import subprocess
import tempfile
import unittest

import yaml


class WindowsRelease(unittest.TestCase):
    def setUp(self):
        workflow = Path(__file__).resolve().parents[2] / "workflows/windows.yaml"
        job = yaml.safe_load(workflow.read_text())["jobs"]["build"]
        build, = [step for step in job["steps"] if "flutter pub get --enforce-lockfile" in step.get("run", "")]
        self.env = build.get("env", {})

    def test_pub_git_processes_accept_long_paths(self):
        # Ignore machine and repository settings so they cannot mask a missing override.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        env.update(self.env)
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(["git", "config", "--type=bool", "--get", "core.longpaths"],
                                    env=env, cwd=directory, capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), "true", result.stderr)

    def test_pub_cache_keeps_plugin_checkout_below_max_path(self):
        # Pub checks out the entire repository, including examples unrelated to Windows.
        cache = self.env.get("PUB_CACHE", "")
        self.assertIn("${{ runner.temp }}", PureWindowsPath(cache).parts)
        root = PureWindowsPath(cache.replace("${{ runner.temp }}", r"D:\a\_temp"))
        checkout = root / "git" / ("packages-" + "a" * 40)
        example = checkout / ("packages/file_selector/file_selector_android/example/android/app/src/androidTest/"
                              "java/dev/flutter/packages/file_selector_android_example/FileSelectorAndroidTest.java")
        self.assertLess(len(str(example)), 260)


if __name__ == "__main__":
    unittest.main()
