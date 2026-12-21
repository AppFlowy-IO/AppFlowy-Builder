"""Exercise the iOS release step with synthetic profiles, archives and Xcode tools."""

import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
import zipfile

import yaml


GITHUB = Path(__file__).resolve().parents[2]
PROFILES = {
    "pp": "com.example.sensitive",
    "wpp": "com.example.sensitive.widget",
    "spp": "com.example.sensitive.share",
}


class IOSRelease(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="sensitive iOS ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ios = self.root / "build/ios"
        self.archive = self.ios / "archive/Fixture App.xcarchive"
        self.archive.mkdir(parents=True)
        self.ipa = self.ios / "ipa/Fixture App.ipa"
        self.ipa.parent.mkdir()
        self.output = self.ios / "distribution/AppFlowy-1.2.3.ipa"
        self.options = self.root / "used.plist"
        with zipfile.ZipFile(self.root / "fixture.ipa", "w") as ipa:
            ipa.writestr("Payload/Fixture App.app/Info.plist", b"fixture")
        for key, identifier in PROFILES.items():
            self.profile(key, identifier)
        self.stub("flutter", 'echo "sensitive compiler output"; exit "${FLUTTER_STATUS:-0}"')
        self.stub("security", """
            [[ "$1 $2 $3" == "cms -D -i" ]]
            cat "$4"
            echo "sensitive profile data" >&2
        """)
        self.stub("xcodebuild", """
            [[ "$1" == -exportArchive && "$2" == -archivePath && -d "$3" ]]
            [[ "$4" == -exportPath && "$6" == -exportOptionsPlist ]]
            cp "$7" "$RUNNER_TEMP/used.plist"
            echo "sensitive export log"
            echo "No signing certificate found for com.example.sensitive" >&2
            mkdir -p "$5"
            if [[ "${SKIP_IPA:-}" != 1 ]]; then
                cp "$RUNNER_TEMP/fixture.ipa" "$5/Fixture App.ipa"
            fi
            exit "${EXPORT_STATUS:-0}"
        """)
        self.stub("codesign", """
            [[ "$1" == --verify && -f "${!#}/Info.plist" ]]
            echo "sensitive signing log" >&2
            exit "${SIGNATURE_STATUS:-0}"
        """)
        workflow = yaml.safe_load((GITHUB / "workflows/ios.yaml").read_text())
        self.script = next(step["run"] for step in workflow["jobs"]["build"]["steps"]
                           if step.get("name") == "Build and export signed IPA")

    def profile(self, key, identifier, team="TEAM", **extra):
        profile = {"TeamIdentifier": [team], "UUID": f"sensitive-{key}",
                   "Entitlements": {"application-identifier": f"PREFIX.{identifier}"}, **extra}
        (self.root / f"build_{key}.mobileprovision").write_bytes(plistlib.dumps(profile))

    def stub(self, name, script):
        path = self.root / name
        path.write_text("#!/bin/bash\nset -eu\n" + script)
        path.chmod(0o755)

    def build(self, error=None, **extra):
        env = {**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}", "RUNNER_TEMP": str(self.root),
               "GITHUB_WORKSPACE": str(GITHUB.parent), "BUILD_VERSION": "1.2.3", "BUILD_NUMBER": "2", **extra}
        result = subprocess.run(["/bin/bash", "-c", self.script], cwd=self.root, env=env,
                                capture_output=True, text=True)
        log = result.stdout + result.stderr
        self.assertNotIn("sensitive", log)
        self.assertNotIn("unbound variable", log)
        if error:
            self.assertNotEqual(result.returncode, 0, log)
            self.assertIn(error, log)
            self.assertFalse(self.output.exists())
        else:
            self.assertEqual(result.returncode, 0, log)
            self.assertEqual(self.output.read_bytes(), (self.root / "fixture.ipa").read_bytes())

    def test_flutter_ipa_needs_no_second_export(self):
        self.ipa.write_bytes((self.root / "fixture.ipa").read_bytes())
        self.build()
        self.assertFalse(self.options.exists())

    def test_archive_only_exports_all_three_targets(self):
        self.build()
        options = plistlib.loads(self.options.read_bytes())
        self.assertEqual(options["method"], "app-store-connect")
        self.assertEqual(options["signingStyle"], "manual")
        self.assertEqual(options["signingCertificate"], "Apple Distribution")
        self.assertEqual(options["destination"], "export")
        self.assertFalse(options["uploadSymbols"])
        self.assertEqual(options["teamID"], "TEAM")
        self.assertEqual(options["provisioningProfiles"], {v: f"sensitive-{k}" for k, v in PROFILES.items()})

    def test_missing_or_multiple_archives_cannot_be_exported(self):
        self.archive.rmdir()
        self.build("exactly one Xcode archive")
        self.archive.mkdir()
        (self.archive.parent / "Other.xcarchive").mkdir()
        self.build("exactly one Xcode archive")

    def test_empty_or_multiple_flutter_packages_cannot_be_published(self):
        self.ipa.touch()
        self.build("exactly one nonempty IPA")
        self.ipa.write_bytes(b"fixture")
        (self.ipa.parent / "Other.ipa").write_bytes(b"fixture")
        self.build("exactly one nonempty IPA")
        self.assertFalse(self.options.exists())

    def test_invalid_profiles_fail_before_export(self):
        self.profile("spp", PROFILES["pp"])
        self.build("provisioning profile")
        self.profile("spp", PROFILES["spp"], team="OTHER")
        self.build("provisioning profile")
        self.profile("spp", PROFILES["spp"], ProvisionedDevices=["sensitive-device"])
        self.build("App Store")
        (self.root / "build_spp.mobileprovision").write_bytes(b"<?xml version='1.0'?><plist>sensitive")
        self.build("provisioning profile")
        self.assertFalse(self.options.exists())

    def test_failed_build_or_export_never_stages_an_ipa(self):
        self.build("compilation failed", FLUTTER_STATUS="1")
        self.assertFalse(self.options.exists())
        self.build("signing certificate", EXPORT_STATUS="1")
        self.build("exactly one nonempty IPA", SKIP_IPA="1")
        self.build("signature", SIGNATURE_STATUS="1")


if __name__ == "__main__":
    unittest.main()
