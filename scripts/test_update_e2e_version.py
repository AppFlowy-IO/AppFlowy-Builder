"""Check how the update tests read the version of an installed Windows app."""

from contextlib import chdir
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch


def load(name):
    path = Path(__file__).resolve().parent / f"update_e2e/{name}.py"
    spec = importlib.util.spec_from_file_location(f"update_e2e_{name}", path)
    module = importlib.util.module_from_spec(spec)
    # This check needs no process list, and its CI job does not install psutil.
    with patch.dict(sys.modules, psutil=MagicMock()):
        spec.loader.exec_module(module)
    return module


class WindowsVersionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_update_accepts_the_build_number_of_a_shorebird_release(self):
        update = load("run")
        host = self.root / "AppFlowy.exe"
        host.touch()
        (self.root / "WinSparkle.dll").touch()
        (self.root / "installer.log").write_text("Installation process succeeded")

        def check(installed):
            with patch.object(update, "PLATFORM", "windows"), patch.object(update, "validate_windows_bundle"), \
                 patch.object(update, "run", return_value=SimpleNamespace(stdout=installed + "\r\n")), \
                 patch.object(update.subprocess, "Popen"), patch.object(update.time, "sleep"), \
                 patch.object(update, "processes_under", return_value=[SimpleNamespace(pid=7)]):
                return update.assert_candidate(self.root, host, SimpleNamespace(version="0.16.0"))

        for installed in ("0.16.0", "0.16.0.0", "0.16.0+3"):
            with self.subTest(installed):
                self.assertEqual(check(installed), 7)
        for installed in ("0.15.3", "0.15.3+3", "0.16.0+1", "0.16.0+30", "0.16.0+3.0", ""):
            with self.subTest(installed), self.assertRaisesRegex(AssertionError, "Installed Windows version"):
                check(installed)

    def previous_version_check(self):
        """Install a stand-in release and return the version check sent to PowerShell."""
        previous = load("install_previous")
        name = "AppFlowy-0.16.0-windows-x86_64.exe"
        release = dict(id=1, tag_name="0.16.0", draft=False, prerelease=False,
                       assets=[dict(id=2, name=name, size=5)])
        commands = []

        def checked(*args):
            commands.append(list(map(str, args)))
            if args[0] == "gh":
                args[-1].write_bytes(b"setup")
            elif str(args[0]).endswith(name):
                (self.root / "AppFlowy").mkdir()
                (self.root / "AppFlowy/AppFlowy.exe").touch()

        environment = {
            "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "SOURCE_TAG": "0.16.0",
            "REPOSITORY": "example/app", "ARCH": "x86_64", "TARGET_TAG": "0.16.1",
            "RUNNER_TEMP": str(self.root), "GITHUB_ENV": str(self.root / "env"),
            "ProgramFiles": str(self.root), "ProgramFiles(x86)": str(self.root / "x86"),
        }
        digest = "sha256:" + previous.hashlib.sha256(b"setup").hexdigest()
        with patch.dict(os.environ, environment), chdir(self.root), patch.object(previous, "checked", checked), \
             patch.object(previous, "gh", return_value=json.dumps(release)), \
             patch.object(previous, "release_asset", return_value=release["assets"][0]), \
             patch.object(previous, "asset_digest", return_value=digest), \
             patch.object(previous.sys, "platform", "win32"), \
             patch.object(previous.platform, "machine", return_value="AMD64"):
            previous.main()
        return commands[-1]

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell is not installed")
    def test_previous_app_may_carry_a_build_number(self):
        *powershell, script = self.previous_version_check()
        # Only the file's version is a stand-in; PowerShell runs the real check.
        stand_in = ("function Get-Item { param($LiteralPath) "
                    "@{ VersionInfo = @{ ProductVersion = $env:INSTALLED } } }; ")
        for installed, accepted in (("0.16.0", True), ("0.16.0.0", True), ("0.16.0+3", True),
                                    ("0.15.3", False), ("0.15.3+3", False), ("not a version", False)):
            with self.subTest(installed):
                result = subprocess.run(
                    [*powershell, stand_in + script], capture_output=True, timeout=120,
                    env={**os.environ, "APP_PATH": "AppFlowy.exe", "SOURCE_VERSION": "0.16.0", "INSTALLED": installed})
                self.assertEqual(result.returncode == 0, accepted, result.stderr)


if __name__ == "__main__":
    unittest.main()
