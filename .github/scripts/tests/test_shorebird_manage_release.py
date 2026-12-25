"""Validate Shorebird dispatch, release boundaries and CLI calls without contacting services."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml


SCRIPTS = Path(__file__).resolve().parents[1]
WORKFLOWS = SCRIPTS.parent / "workflows"
sys.path.insert(0, str(SCRIPTS))
import release_input
import shorebird_manage


class ShorebirdPlanTests(unittest.TestCase):
    def setUp(self):
        self.settings = {"operation": "release", "android_build_number": "1790000123"}
        self.app = "a1234567-1234-5678-abcd-012345678900"
        self.plan = dict(source="c" * 40, version="0.16.0", internal_build="0", android_build_type="both",
                         bundles={"android-arm64": "a" * 64, "ios-arm64": "b" * 64}, update=None)

    def patch_settings(self, operation, bundles):
        ids = {target.partition("-")[0]: i for i, target in enumerate(bundles, start=1)}
        return dict(self.settings, operation=operation, app_id=self.app, release_ids=ids)

    def test_reuse_exact_build_number_for_all_shorebird_operations(self):
        for operation in ("release", "dry-run", "patch"):
            for bundles in (self.plan["bundles"], {"ios-arm64": "a" * 64}, {"android-arm64": "a" * 64}):
                with self.subTest(operation=operation, targets=list(bundles)):
                    out = io.StringIO()
                    settings = self.settings if operation == "release" else self.patch_settings(operation, bundles)
                    release_input.publish_plan(dict(self.plan, bundles=bundles, shorebird=settings), out)
                    fields = dict(line.split("=", 1) for line in out.getvalue().splitlines())
                    self.assertEqual(fields["build_number"], self.settings["android_build_number"])
                    self.assertEqual(fields["shorebird"], operation)
                    if operation == "release":
                        self.assertEqual(fields["registration"], "")
                    else:
                        self.assertNotIn(" ", fields["registration"])
                        self.assertEqual(json.loads(fields["registration"]),
                                         dict(app_id=self.app, release_ids=settings["release_ids"]))
        out = io.StringIO()
        release_input.publish_plan(self.plan, out)
        self.assertIn("shorebird=\n", out.getvalue())
        self.assertIn("registration=\n", out.getvalue())

    def test_patch_needs_exact_registration_and_release_cannot_supply_one(self):
        for operation in ("dry-run", "patch"):
            valid = self.patch_settings(operation, self.plan["bundles"])
            invalid = [dict(self.settings, operation=operation), dict(valid, operation="release"),
                       dict(valid, app_id="bad"), dict(valid, app_id=None), dict(valid, extra=True)]
            invalid += [dict(valid, release_ids=ids) for ids in (
                None, [], {}, {"android": 1}, {"android": 1, "windows": 2}, {"android": 1, "ios": 2, "linux": 3},
                {"android": 1, "ios": 1}, {"android": True, "ios": 2}, {"android": 0, "ios": 2},
                {"android": "1", "ios": 2}, {"android": 1.0, "ios": 2})]
            for settings in invalid:
                with self.subTest(settings=settings):
                    out = io.StringIO()
                    with self.assertRaises(ValueError):
                        release_input.publish_plan(dict(self.plan, shorebird=settings), out)
                    self.assertEqual(out.getvalue(), "")

    def test_reject_invalid_manifest_before_any_output(self):
        bad = [None, "patch", {}, {"operation": "release"}, dict(self.settings, extra=1),
               dict(self.settings, operation="promote"), dict(self.settings, operation="patch\nother=1")]
        bad += [dict(self.settings, android_build_number=n)
                for n in (1, True, "", "0", "01", "1\n", "1.0", "-1", "2100000001")]
        for settings in bad:
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                release_input.publish_plan(dict(self.plan, shorebird=settings), io.StringIO())

    def test_mixed_releases_keep_native_policy_and_paired_linux_binaries(self):
        platforms = {name: f"{n:x}" * 64 for n, name in enumerate(release_input.LIBRARIES)}
        policy = {"version": "0.16.0", "minimum_server_version": "0.17.2"}
        mixed = dict(self.plan, shorebird=self.settings, bundles=platforms, update=policy)
        with tempfile.TemporaryDirectory() as directory, patch.object(
                release_input, "Path", side_effect=lambda name: Path(directory) / name):
            release_input.publish_plan(mixed, io.StringIO())
            self.assertEqual(json.loads((Path(directory) / "desktop-update.json").read_bytes()), policy)
        for missing in ("linux-arm64", "linux-x86_64"):
            with self.assertRaises(ValueError):
                release_input.check_plan(dict(mixed, bundles={k: v for k, v in platforms.items() if k != missing}))
        for update in (None, {}, dict(policy, version="0.17.0")):
            with self.assertRaises(ValueError):
                release_input.check_plan(dict(mixed, update=update))

    def test_desktop_patches_skip_update_metadata_and_only_claim_linux_x64(self):
        linux = {"linux-x86_64": "f" * 64}
        for operation in ("patch", "dry-run"):
            for bundles in (linux, {"windows-x86_64": "c" * 64}, {"macos-universal": "d" * 64},
                            {**self.plan["bundles"], **linux}):
                settings = self.patch_settings(operation, bundles)
                plan = dict(self.plan, shorebird=settings, bundles=bundles)
                output = io.StringIO()
                with patch.object(release_input, "Path") as path:
                    release_input.publish_plan(plan, output)
                    path.assert_not_called()
                fields = dict(line.split("=", 1) for line in output.getvalue().splitlines())
                if "linux-x86_64" in bundles:
                    self.assertEqual(json.loads(fields["linux"]), {"x86_64": self.plan["source"] + "-" + "f" * 64})
                with self.assertRaises(ValueError):
                    release_input.check_plan(dict(plan, bundles={**bundles, "linux-arm64": "e" * 64}))
                with self.assertRaises(ValueError):
                    release_input.check_plan(dict(plan, update={"version": "0.16.0", "minimum_server_version": "0.17.2"}))

    def test_patch_uses_same_trusted_relay_with_no_package_permissions_or_signing_keys(self):
        jobs = yaml.safe_load((WORKFLOWS / "release.yml").read_text())["jobs"]
        action = yaml.safe_load((SCRIPTS.parent / "actions/release-input/action.yml").read_text())
        self.assertEqual(action["outputs"]["shorebird"]["value"], "${{ steps.claim.outputs.shorebird }}")
        self.assertEqual(jobs["prepare"]["outputs"]["shorebird"], "${{ steps.plan.outputs.shorebird }}")
        draft = next(s for s in jobs["prepare"]["steps"] if s.get("id") == "release")
        self.assertEqual(draft["if"], "steps.plan.outputs.shorebird == '' || steps.plan.outputs.shorebird == 'release'")
        self.assertIn("needs.prepare.outputs.upload_url != ''", jobs["publish"]["if"])
        metadata = next(s for s in jobs["prepare"]["steps"] if s.get("name") == "Preserve desktop update metadata")
        self.assertIn(draft["if"], metadata["if"])
        for platform in ("android", "ios", "macos", "windows", "linux"):
            build, patch_job = jobs["build-" + platform], jobs["patch-" + platform]
            self.assertEqual(build["with"], patch_job["with"])
            self.assertEqual(build["uses"], patch_job["uses"])
            self.assertEqual(build["with"]["shorebird"], "${{ needs.prepare.outputs.shorebird }}")
            self.assertIn("needs.prepare.outputs.upload_url != ''", build["if"])
            self.assertIn("shorebird == 'release'", build["secrets"]["SHOREBIRD_TOKEN"])
            self.assertIn("shorebird == 'patch'", patch_job["if"])
            self.assertIn("shorebird == 'dry-run'", patch_job["if"])
            self.assertEqual(patch_job["permissions"], {"contents": "read", "id-token": "write"})
            self.assertIn("SHOREBIRD_TOKEN", patch_job["secrets"])
            self.assertNotRegex(str(patch_job["secrets"]), "KEYSTORE|PASSWORD|CERTIFICATE|PROVISION_PROFILE|NOTARY|CODESIGN")
            workflow = yaml.safe_load((WORKFLOWS / (platform + ".yaml")).read_text())
            secrets = workflow[True]["workflow_call"]["secrets"]
            required = {name for name, spec in secrets.items() if spec["required"]}
            self.assertTrue(required <= patch_job["secrets"].keys() <= secrets.keys())
            # A reusable job cannot elevate the patch caller's token, even
            # when the job itself runs only on a normal release.
            for child in workflow["jobs"].values():
                permissions = child.get("permissions", workflow.get("permissions", {}))
                self.assertNotEqual(permissions.get("contents"), "write")
        for platform, version in (("ios", "1"), ("macos", "${{ needs.prepare.outputs.version }}"),
                                  ("windows", "3"), ("linux", "4")):
            self.assertEqual(jobs["patch-" + platform]["with"]["build_number"], version)


class ManagePatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.summary = Path(tmp.name) / "summary"
        self.env = dict(INTERNAL_BUILD="0", OPERATION="promote", PLATFORM="android",
                        RELEASE_VERSION="0.16.0+1790000123", PATCH_NUMBER="7", PERCENTAGE="0.25",
                        SHOREBIRD_APP_ID="a1234567-1234-5678-abcd-012345678900",
                        SHOREBIRD_INTERNAL_APP_ID="b1234567-1234-5678-abcd-012345678900",
                        SHOREBIRD_TOKEN="test-only", GITHUB_STEP_SUMMARY=str(self.summary))
        self.env["REGISTRATION"] = self.env["SHOREBIRD_APP_ID"] + "/91"
        self.release = dict(id=91, app_id=self.env["SHOREBIRD_APP_ID"], version=self.env["RELEASE_VERSION"],
                            platforms={"android": {"status": "active"}})
        self.before = dict(id=123, number=7, platform="android", channel="staging", is_rolled_back=False, artifacts=[],
                           rollout_percentage=100)
        self.result = dict(app_id=self.env["SHOREBIRD_APP_ID"], release_version=self.env["RELEASE_VERSION"],
                           patch_number=7, changed=True, track="stable",
                           patches=[dict(self.before, channel="stable", rollout_percentage=0.25)])

    def run_manage(self, *, live=None, live_release=None, **changes):
        # Shorebird 1.6.162 commands/patches/* emit a ReleasePatch per platform.
        # info only returns patch + patches, mutations also echo the target.
        def response(command, data):
            if "patches" in data:
                data = dict(data, patch=data["patches"][0] if data["patches"] else None)
            meta = dict(command=command, version="1.6.162")
            return subprocess.CompletedProcess([], 0, json.dumps(dict(status="success", data=data, meta=meta)))

        replies = [
            response("releases info", {"release": self.release}),
            response("patches info", {"patches": [self.before]}),
            response("patches " + changes.get("OPERATION", "promote"), self.result),
            response("releases info", {"release": live_release if live_release is not None else self.release}),
            response("patches info", {"patches": [live] if live else self.result["patches"]}),
        ]
        with patch.dict(os.environ, {**self.env, **changes}, clear=True), \
                patch.object(subprocess, "run", side_effect=replies) as self.cli:
            shorebird_manage.manage()
        return [c.args[0] for c in self.cli.call_args_list]

    def test_protected_manual_workflow(self):
        flow = yaml.safe_load((WORKFLOWS / "shorebird_manage.yml").read_text())
        self.assertEqual(set(flow[True]), {"workflow_dispatch"})
        self.assertEqual(flow["permissions"], {"contents": "read"})
        self.assertEqual(flow[True]["workflow_dispatch"]["inputs"]["platform"]["options"],
                         ["android", "ios", "macos", "windows", "linux"])
        job = flow["jobs"]["manage"]
        self.assertEqual(job["environment"], "shorebird-production")
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        env = job["steps"][-1]["env"]
        inputs = flow[True]["workflow_dispatch"]["inputs"]
        self.assertTrue(inputs["registration"]["required"])
        self.assertTrue(inputs["expected_sha"]["required"])
        for name in inputs.keys() - {"expected_sha"}:
            self.assertEqual(env[name.upper()], "${{ inputs." + name + " }}")
        self.assertNotIn("SHOREBIRD_TOKEN", str(job["steps"][:-1]))

    def test_dispatch_must_fail_before_checkout_if_main_moved(self):
        job = yaml.safe_load((WORKFLOWS / "shorebird_manage.yml").read_text())["jobs"]["manage"]
        guard = job["steps"][0]
        self.assertNotIn("expected_sha", job["if"])
        self.assertNotIn("if", guard)
        self.assertNotIn("continue-on-error", guard)
        self.assertEqual(guard["env"], {"EXPECTED_SHA": "${{ inputs.expected_sha }}"})
        sha = "a" * 40
        for expected, actual, code in ((sha, sha, 0), (sha, "b" * 40, 1), ("", "", 1),
                                       (sha.upper(), sha.upper(), 1), (sha[:39], sha[:39], 1), ("*", sha, 1)):
            with self.subTest(expected=expected, actual=actual):
                result = subprocess.run([guard["shell"], "-ec", guard["run"]], capture_output=True,
                                        env=dict(EXPECTED_SHA=expected, GITHUB_SHA=actual))
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)

    def test_promote_targets_only_staged_platform_then_raise_stable(self):
        args = ["--app-id=" + self.env["SHOREBIRD_APP_ID"], "--platforms=android",
                "--release-version=0.16.0+1790000123", "--patch-number=7"]
        lookup = ["shorebird", "releases", "info", args[0], args[2], "--json"]
        self.assertEqual(self.run_manage(), [
            lookup,
            ["shorebird", "patches", "info", *args, "--json"],
            ["shorebird", "patches", "promote", *args, "--track=stable", "--rollout=0.25", "--json"],
            lookup,
            ["shorebird", "patches", "info", *args, "--json"],
        ])
        self.assertIn("stable at 0.25%", self.summary.read_text())
        self.before = self.result["patches"][0]
        self.result.pop("track")
        self.result.update(patches=[dict(self.before, rollout_percentage=100)], action="rollout", rollout_percentage=100)
        self.assertEqual(self.run_manage(OPERATION="rollout", PERCENTAGE="100")[2],
                         ["shorebird", "patches", "rollout", *args, "--percentage=100", "--json"])

    def test_internal_ios_rollback_and_repeat(self):
        self.before.update(platform="ios")
        self.result.pop("track")
        self.result.update(app_id=self.env["SHOREBIRD_INTERNAL_APP_ID"], release_version="0.16.0+1",
                           patches=[dict(self.before, is_rolled_back=True)], action="rollback")
        self.release.update(app_id=self.result["app_id"], version=self.result["release_version"],
                            platforms={"ios": {"status": "active"}})
        for already_rolled_back in (False, True):
            self.result["changed"] = not already_rolled_back
            self.before["is_rolled_back"] = already_rolled_back
            calls = self.run_manage(OPERATION="rollback", PERCENTAGE="", INTERNAL_BUILD="1",
                                    PLATFORM="ios", RELEASE_VERSION="0.16.0+1",
                                    REGISTRATION=self.result["app_id"] + "/91")
            self.assertEqual(calls[2], ["shorebird", "patches", "rollback", "--app-id=" + self.result["app_id"],
                                        "--platforms=ios", "--release-version=0.16.0+1", "--patch-number=7", "--json"])
        self.assertIn("already applied", self.summary.read_text())

    def test_desktop_management_requires_matching_platform_and_build(self):
        for platform, build in (("macos", "0.16.0"), ("windows", "3"), ("linux", "4")):
            version = f"0.16.0+{build}"
            self.release.update(version=version, platforms={platform: {"status": "active"}})
            self.before.update(platform=platform)
            self.result["patches"][0].update(platform=platform)
            self.result.update(release_version=version)
            for command in self.run_manage(PLATFORM=platform, RELEASE_VERSION=version):
                if command[1] == "patches":
                    self.assertIn(f"--platforms={platform}", command)
                self.assertIn(f"--release-version={version}", command)
            with self.assertRaises(SystemExit):
                self.run_manage(PLATFORM=platform, RELEASE_VERSION="0.16.0+1")
            self.cli.assert_not_called()

    def test_invalid_inputs_never_run_cli(self):
        bad = [dict(OPERATION="rollforward"), dict(OPERATION="rollback"), dict(INTERNAL_BUILD="1"),
               dict(PLATFORM="ios"), dict(PLATFORM="android,ios"), dict(RELEASE_VERSION="latest"),
               dict(RELEASE_VERSION="0.16.0+1\n"), dict(PATCH_NUMBER="0"), dict(PATCH_NUMBER="1 --track=beta"),
               dict(SHOREBIRD_APP_ID=self.env["SHOREBIRD_INTERNAL_APP_ID"]), dict(SHOREBIRD_TOKEN="")]
        bad += [dict(PERCENTAGE=value) for value in ("", "0", "100.01", "-1", "0.001", "nan", "1e2", "25%")]
        bad += [dict(REGISTRATION=value) for value in ("", self.env["REGISTRATION"].upper(), "bad/91")]
        bad += [dict(REGISTRATION=self.env["SHOREBIRD_APP_ID"] + "/" + value)
                for value in ("", "0", "091", "91.0", "91/2", "91\n")]
        for changes in bad:
            with self.subTest(changes=changes), self.assertRaises(SystemExit):
                self.run_manage(**changes)
            self.cli.assert_not_called()

    def test_swapped_app_ids_cannot_send_an_internal_rollback_to_production(self):
        internal, production = self.env["SHOREBIRD_INTERNAL_APP_ID"], self.env["SHOREBIRD_APP_ID"]
        with self.assertRaisesRegex(SystemExit, "registration"):
            self.run_manage(OPERATION="rollback", INTERNAL_BUILD="1", PERCENTAGE="",
                            SHOREBIRD_INTERNAL_APP_ID=production, SHOREBIRD_APP_ID=internal,
                            REGISTRATION=internal + "/91")
        self.cli.assert_not_called()

    def test_release_identity_must_match_before_any_patch_command_and_again_after_mutation(self):
        for invalid in (dict(app_id=self.env["SHOREBIRD_INTERNAL_APP_ID"]), dict(version="0.16.0+1"),
                        dict(id=92), dict(id=91.0), dict(platforms={"ios": {}}), dict(platforms=None)):
            with self.subTest(invalid=invalid), patch.dict(self.release, invalid), \
                    self.assertRaisesRegex(SystemExit, "registration"):
                self.run_manage()
            self.assertEqual(self.cli.call_count, 1)
        with self.assertRaisesRegex(SystemExit, "registration"):
            self.run_manage(live_release=dict(self.release, id=92))
        self.assertEqual(self.cli.call_count, 4)
        self.assertFalse(self.summary.exists())

    def test_verify_track_before_mutation_and_identity_after_it(self):
        for before in (dict(platform="ios"), dict(number=8), dict(is_rolled_back=True), dict(channel="stable")):
            with patch.dict(self.before, before), self.assertRaises(SystemExit):
                self.run_manage()
            self.assertEqual(self.cli.call_count, 2)
        with self.assertRaises(SystemExit):
            self.run_manage(OPERATION="rollout")
        self.assertEqual(self.cli.call_count, 2)
        with patch.dict(self.before, channel="stable"), self.assertRaises(SystemExit):
            self.run_manage(OPERATION="rollout", PERCENTAGE="99")
        self.assertEqual(self.cli.call_count, 2)
        for bad in (dict(app_id="another"), dict(track="beta"), dict(patches=[]), dict(patches=[self.before, self.before]),
                    dict(patches=[dict(self.before, id=321)]), dict(release_version="0.16.0+2")):
            with patch.dict(self.result, bad), self.assertRaises(SystemExit):
                self.run_manage()
            self.assertEqual(self.cli.call_count, 3)
        self.assertFalse(self.summary.exists())

    def test_pending_promotion_is_not_reported_as_live(self):
        with self.assertRaisesRegex(SystemExit, "pending approvals"):
            self.run_manage(live=self.before)
        self.assertEqual(self.cli.call_count, 5)
        self.assertFalse(self.summary.exists())


if __name__ == "__main__":
    unittest.main()
