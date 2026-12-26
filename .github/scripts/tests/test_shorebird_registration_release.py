"""Verify the registration exchanged between Builder and the private controller."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import shorebird_registration


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.public = "eeeeeeee-0000-4000-8000-000000000000"
        self.internal = "aaaaaaaa-1111-4111-8111-111111111111"
        self.env = dict(RELEASE_SOURCE="a" * 40, BUILD_VERSION="1.2.3", INTERNAL_BUILD="0", BUILD_NUMBER="1790000123",
                        SHOREBIRD_APP_ID=self.public, SHOREBIRD_INTERNAL_APP_ID=self.internal, GITHUB_RUN_ID="301")
        self.builds = dict(ios="2", android="1790000123", macos="1.2.3", windows="3", linux="4")
        self.ids = {platform: i for i, platform in enumerate(self.builds, start=100)}

    def inputs(self, targets, internal=False):
        env = dict(self.env, TARGETS=" ".join(targets), INTERNAL_BUILD="1" if internal else "0")
        # Only iOS has a different build number for each audience.
        for platform, build in dict(self.builds, ios="1" if internal else "2").items():
            record = dict(platform=platform, source=env["RELEASE_SOURCE"], release_id=self.ids[platform],
                          app_id=self.internal if internal else self.public, version="1.2.3+" + build)
            env[platform.upper()] = json.dumps(record) if platform in targets else ""
        return env

    def test_collects_only_the_selected_platforms_for_each_audience(self):
        for targets in (list(reversed(self.builds)), ["ios"], ["windows", "linux"]):
            for internal in (False, True):
                with self.subTest(targets=targets, internal=internal), tempfile.TemporaryDirectory() as directory:
                    env = self.inputs(targets, internal)
                    subprocess.run([sys.executable, "-I", "-B", SCRIPTS / "shorebird_registration.py"],
                                   check=True, cwd=directory, env=env)
                    result = json.loads((Path(directory) / "registration.json").read_bytes())
                    self.assertEqual(result, dict(builder_run=301, source=env["RELEASE_SOURCE"], version="1.2.3",
                                                  internal_build=env["INTERNAL_BUILD"],
                                                  app_id=self.internal if internal else self.public,
                                                  release_ids={platform: self.ids[platform] for platform in targets}))

    def test_rejects_missing_extra_and_mismatched_registrations(self):
        env = self.inputs(["ios", "android"])
        ios = json.loads(env["IOS"])
        invalid = [dict(TARGETS=targets) for targets in ("", "ios", "ios ios", "ios android linux", "ios other")]
        invalid += [dict(IOS=""), dict(IOS="not json"), dict(IOS=env["ANDROID"]),
                    dict(GITHUB_RUN_ID="0"), dict(BUILD_NUMBER="1"), dict(INTERNAL_BUILD="1")]
        invalid += [dict(IOS=json.dumps(dict(ios, **fields))) for fields in (
            dict(platform="android"), dict(source="b" * 40), dict(app_id=self.internal), dict(extra=True),
            dict(version="1.2.3+1"), dict(release_id=self.ids["android"]), dict(release_id=False),
            dict(release_id="100"), dict(release_id=0))]
        for changes in invalid:
            with self.subTest(changes=changes), patch.dict("os.environ", {**env, **changes}, clear=True):
                with self.assertRaises(ValueError):
                    shorebird_registration.collect()

    def test_internal_ios_build_cannot_register_with_the_production_number(self):
        env = self.inputs(["ios"], internal=True)
        with patch.dict("os.environ", env, clear=True):
            shorebird_registration.collect()
        env["IOS"] = env["IOS"].replace("1.2.3+1", "1.2.3+2")
        with patch.dict("os.environ", env, clear=True), self.assertRaisesRegex(ValueError, "selected build"):
            shorebird_registration.collect()


if __name__ == "__main__":
    unittest.main()
