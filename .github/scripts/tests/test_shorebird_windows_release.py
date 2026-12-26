"""Send the real Windows commands through PowerShell to a launcher that records its arguments."""

from contextlib import chdir
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import shorebird


APP = "aaaaaaaa-1111-4111-8111-111111111111"
LAUNCHER = '''
Add-Content -LiteralPath $env:RECEIVED -Value (ConvertTo-Json -Compress -InputObject @($args))
Get-Content -Raw -LiteralPath $env:REPLY
'''
# Like the real one, this launcher starts the CLI as a child and waits for it.
WAITING = "& $env:PYTHON -I -c $env:CLI"
CLI = "import os, time; open(os.environ['CHILD'], 'w').write(str(os.getpid())); time.sleep(300)"


@unittest.skipUnless(os.name == "nt", "Only Windows starts the Shorebird CLI through PowerShell")
class WindowsLauncher(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Runner Temp ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.launcher = self.root / ".shorebird/bin/shorebird.ps1"
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text(LAUNCHER)
        (self.root / "pubspec.yaml").write_text("name: fixture\nflutter:\n\n  assets:\n    - assets/\n")
        (self.root / "pubspec.lock").write_text("locked")
        packages = self.root / ".dart_tool/package_config.json"
        packages.parent.mkdir()
        packages.write_text(json.dumps(dict(configVersion=2, packages=[dict(name="fixture", rootUri="../")])))
        self.reply, self.received = self.root / "reply.json", self.root / "received"
        # A drive letter and spaces, like the paths on GitHub's runners.
        self.defines = str(self.root / "client-defines.json")
        self.env = dict(USERPROFILE=temp.name, RUNNER_TEMP=temp.name, REPLY=str(self.reply),
                        RECEIVED=str(self.received), INTERNAL_BUILD="1", SHOREBIRD_INTERNAL_APP_ID=APP,
                        SHOREBIRD_APP_ID=APP.replace("a", "e"),
                        SHOREBIRD_REGISTRATION=json.dumps(dict(app_id=APP, release_ids=dict(windows=159))),
                        RELEASE_BUNDLE="a" * 40 + "-" + "b" * 64, GITHUB_STEP_SUMMARY=str(self.root / "summary"),
                        BUILD_VERSION="1.2.3", BUILD_NUMBER="3", FLUTTER_VERSION="3.50.4", SHOREBIRD_TOKEN="fixture")

    def check(self, operation, commands, **data):
        """Compare what Builder sends with what the launcher gets."""
        self.reply.write_text(json.dumps(dict(status="success", data=dict(app_id=APP, **data))))
        with chdir(self.root), patch.dict(os.environ, self.env), \
                patch.object(subprocess, "Popen", side_effect=subprocess.Popen) as start:
            operation("windows")
        sent = [call.args[0][4:] for call in start.call_args_list]
        self.assertEqual([command[:2] for command in sent], commands)
        self.assertIn(self.defines, sent[-1])
        self.assertEqual([json.loads(line) for line in self.received.read_text().splitlines()], sent)

    def test_release_arguments_arrive_whole(self):
        built = dict(platform="windows", release_version="1.2.3+3",
                     path=str(self.root / "build/shorebird/release-windows-x64.json"))
        self.check(shorebird.build_release, [["releases", "list"], ["release", "windows"]],
                   releases=[], manifests=[built])

    def test_patch_arguments_arrive_whole(self):
        target = dict(platform="windows", release_version="1.2.3+3", release_id=159)
        release = dict(id=159, version="1.2.3+3", platforms={"windows": {"status": "active"}})
        self.check(lambda platform: shorebird.patch(platform, dry_run=False),
                   [["releases", "list"], ["patch", "windows"], ["patch", "windows"]], **target,
                   releases=[release], dry_run=True, track="staging", patches=[dict(target, patch_number=1)])

    def test_time_limit_also_ends_the_cli(self):
        self.launcher.write_text(WAITING)
        child = self.root / "child"
        started = time.monotonic()
        with patch.dict(os.environ, self.env, PYTHON=sys.executable, CLI=CLI, CHILD=str(child)):
            with self.assertRaisesRegex(shorebird.CommandFailed, "did not finish within"):
                shorebird.run_cli("releases", "list", timeout=30)
        self.assertLess(time.monotonic() - started, 120)
        listed = subprocess.run(["tasklist", "/FI", "PID eq " + child.read_text(), "/NH"], capture_output=True,
                                text=True, check=True).stdout
        self.assertNotIn(child.read_text(), listed.split())


if __name__ == "__main__":
    unittest.main()
