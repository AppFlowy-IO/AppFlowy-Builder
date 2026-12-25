"""Exercise release workflow commands with an offline Shorebird CLI."""

from contextlib import chdir
import json
import os
from pathlib import Path, PureWindowsPath
import plistlib
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

GITHUB = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(GITHUB / "scripts"))
import shorebird


PUBLIC = "eeeeeeee-0000-4000-8000-000000000000"
INTERNAL = "aaaaaaaa-1111-4111-8111-111111111111"
RELEASE_IDS = dict(android=157, ios=158, windows=159, macos=160, linux=161)
CLI = '''
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
with open("calls", "a") as file:
    print(json.dumps(args), file=file)
print("sensitive ::error::private output", file=sys.stderr)
app = os.environ["SHOREBIRD_INTERNAL_APP_ID" if os.environ["INTERNAL_BUILD"] == "1" else "SHOREBIRD_APP_ID"]
if args[0] == "api":
    assert args == ["api", "GET", "/apps/" + app]
    reporting = os.getenv("CRASH_REPORTING")
    enabled = reporting == "on" or (reporting == "after-check" and Path("preflight").exists())
    print(json.dumps(dict(app_id=app, crash_reporting_enabled=enabled)))
    sys.exit(0)
assert args[-1] == "--json"
if os.getenv("FAIL"):
    print("sensitive output")
    sys.exit(1)
if os.getenv("CHANGE_LOCK"):
    Path("pubspec.lock").write_text("changed")
version = os.environ["BUILD_VERSION"] + "+" + os.environ["BUILD_NUMBER"]
ids = json.loads(os.environ["FAKE_RELEASE_IDS"])
result = {"app_id": app}
if args[1] == "--upload-from":
    platform = json.loads(Path(args[2]).read_text())["release_type"]
    result.update(platforms=[platform], releases=[dict(id=ids[platform], app_id=app, version=version)])
elif args[0] == "release":
    platform = args[1]
    target = "windows-x64" if platform == "windows" else platform
    manifest = Path("build/shorebird") / f"release-{target}.json"
    manifest.parent.mkdir(parents=True)
    if os.getenv("CRASH_REPORTING") == "on":
        (manifest.parent / "symbols").mkdir()
    manifest.write_text(json.dumps(dict(app_id=app, release_type=platform, release_version=version,
                            flutter_version=os.environ["FLUTTER_VERSION"], patch_signing={"mode": "managed"})))
    result.update(manifests=[dict(platform=platform, release_version=version, path=str(manifest.absolute()))])
else:
    assert os.environ["GIT_CEILING_DIRECTORIES"] == str(Path.cwd().parent)
    target = dict(platform=args[1], release_version=version, release_id=ids[args[1]])
    if "--dry-run" in args:
        Path("preflight").touch()
        if os.getenv("CHANGE_PACKAGES"):
            # Like the real patch CLI, leave pubspec.lock as it was.
            config = Path(".dart_tool/package_config.json")
            config.write_text(config.read_text().replace("dep-1.0.0", "dep-2.0.0"))
        result.update(target, dry_run=True)
        result.update(json.loads(os.getenv("PREFLIGHT", "{}")))
    else:
        target.update(json.loads(os.getenv("STAGED", "{}")))
        result.update(track="staging", patches=[dict(target, patch_number=19)])
print(json.dumps({"status": "success", "data": result}))
'''


def steps(platform, job_id=None):
    workflow = yaml.safe_load((GITHUB / f"workflows/{platform}.yaml").read_text())
    job = workflow["jobs"][job_id or ("universal" if platform == "macos" else "build")]
    return {step["name"]: step for step in job["steps"] if "name" in step}


class ShorebirdRelease(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Shorebird CI ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cli = self.root / "shorebird"
        cli.write_text("#!" + sys.executable + " -I\n" + CLI)
        cli.chmod(0o755)
        self.summary = self.root / "summary"
        self.output = self.root / "output"
        self.env = dict(os.environ, GITHUB_WORKSPACE=str(GITHUB.parent), RUNNER_TEMP=str(self.root),
                        PATH=str(self.root) + os.pathsep + os.environ["PATH"], GITHUB_STEP_SUMMARY=str(self.summary),
                        GITHUB_OUTPUT=str(self.output), FAKE_RELEASE_IDS=json.dumps(RELEASE_IDS),
                        SHOREBIRD_REGISTRATION=json.dumps(dict(app_id=INTERNAL, release_ids=RELEASE_IDS)),
                        INTERNAL_BUILD="1", SHOREBIRD_APP_ID=PUBLIC, SHOREBIRD_INTERNAL_APP_ID=INTERNAL,
                        RELEASE_BUNDLE="a" * 40 + "-" + "b" * 64, FLUTTER_VERSION="3.44.9", BUILD_TYPE="both",
                        BUILD_VERSION="1.2.3", BUILD_NUMBER="1", SHOREBIRD_TOKEN="sensitive")
        self.pubspec = self.root / "pubspec.yaml"
        self.pubspec.write_text("name: fixture\nflutter:\n  generate: true\n\n  assets:\n    - assets/\n")
        (self.root / "pubspec.lock").write_text("locked")
        self.config = self.root / ".dart_tool/package_config.json"
        self.config.parent.mkdir()
        self.config.write_text(json.dumps(dict(configVersion=2, packages=[
            dict(name="fixture", rootUri="../"), dict(name="dep", rootUri="file:///pub/dep-1.0.0")])))

    def execute(self, platform, mode, step=None, fail=False):
        if not step:
            step = "Check or stage a Shorebird patch"
        delayed = platform == "linux" and step == "Publish the verified Shorebird baseline"
        command = steps(platform, "register-linux" if delayed else None)[step]["run"]
        # The Windows Shorebird steps are single Python invocations. Use the
        # equivalent bash environment reference on these Unix test hosts.
        if platform == "windows":
            command = command.replace("$env:GITHUB_WORKSPACE", "$GITHUB_WORKSPACE")
        result = subprocess.run(["bash", "-eo", "pipefail", "-c", command], cwd=self.root,
                                env=dict(self.env, SHOREBIRD_MODE=mode), capture_output=True, text=True)
        output = result.stdout + result.stderr
        self.assertNotIn("sensitive", output)
        self.assertEqual(result.returncode == 0, not fail, output)
        path = self.root / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_apk_and_aab_built_together_then_publish_only_the_manifest(self):
        build, = self.execute("android", "release", "Build AppFlowy")
        self.assertFalse(self.summary.exists())
        self.assertEqual(build[:2], ["release", "android"])
        for flag in ("--no-upload", "--artifact=apk", "--pub", "--target-platform=android-arm64",
                     "--build-name=1.2.3", "--build-number=1", "--flutter-version=3.44.9",
                     "--patch-signing", "--dart-define=APPFLOWY_SHOREBIRD=true",
                     f"--dart-define-from-file={self.root}/client-defines.json"):
            self.assertIn(flag, build)
        self.assertNotIn("--obfuscate", build)
        self.assertNotIn("--split-debug-info", str(build))
        self.assertEqual(yaml.safe_load(self.pubspec.read_text())["flutter"]["assets"], ["shorebird.yaml", "assets/"])
        config = yaml.safe_load((self.root / "shorebird.yaml").read_text())
        self.assertEqual(config["app_id"], INTERNAL)
        self.assertFalse(config["auto_update"])
        self.assertEqual(config["patch_verification"], "strict")
        self.assertEqual(config["assets"]["max_size_bytes"], 0)
        _, publish = self.execute("android", "release", "Publish the verified Shorebird baseline")
        self.assertEqual(publish, ["release", "--upload-from", "build/shorebird/release-android.json", "--json"])
        self.assertIn("1.2.3+1", self.summary.read_text())
        self.assertIn("a" * 40, self.summary.read_text())
        self.assert_registration("android")

    def assert_registration(self, platform):
        key, value = self.output.read_text().strip().split("=", 1)
        self.assertEqual(key, "registration")
        self.assertNotIn(" ", value)
        self.assertEqual(json.loads(value), dict(app_id=INTERNAL, release_id=RELEASE_IDS[platform],
                                                 version="1.2.3+" + self.env["BUILD_NUMBER"],
                                                 platform=platform, source="a" * 40))

    def test_invalid_published_release_never_produces_registration(self):
        self.execute("android", "release", "Build AppFlowy")
        release = dict(app_id=INTERNAL, version="1.2.3+1")
        with chdir(self.root), patch.dict(os.environ, self.env):
            for fields in ({}, {"id": True}, {"id": "157"}, {"id": 0}, {"id": 1.5},
                           {"id": 157, "app_id": PUBLIC}, {"id": 157, "version": "1.2.3+2"}):
                response = dict(app_id=INTERNAL, platforms=["android"], releases=[{**release, **fields}])
                with self.subTest(fields=fields), patch.object(shorebird, "run_cli", return_value=response):
                    with self.assertRaises(SystemExit):
                        shorebird.publish_release("android")
                    self.assertFalse(self.output.exists())
                    self.assertFalse(self.summary.exists())

    def test_obfuscation_requires_compatible_flutter(self):
        self.env.update(FLUTTER_VERSION="3.50.4", BUILD_TYPE="appbundle")
        build, = self.execute("android", "release", "Build AppFlowy")
        self.assertIn("--obfuscate", build)
        self.assertIn("--split-debug-info=./debug_info", build)
        self.assertIn("--artifact=aab", build)

    def prepare_macos(self, mode):
        workflow = steps("macos")
        prepare = "Prepare macOS Shorebird build"
        self.assertEqual(workflow[prepare]["if"], "env.SHOREBIRD_MODE != ''")
        self.assertLess(list(workflow).index(prepare), list(workflow).index("Install Shorebird and its pinned Flutter SDK"))
        self.env.update(BUILD_NUMBER="1.2.3", GITHUB_ENV=str(self.root / "env"))
        path = self.root / "macos/Runner/Release.entitlements"
        path.parent.mkdir(parents=True)
        original = {"com.apple.security.network.client": True, "com.apple.security.device.microphone": True}
        path.write_bytes(plistlib.dumps(original))
        self.execute("macos", mode, prepare, fail=True)
        self.assertEqual(plistlib.loads(path.read_bytes()), original)
        (self.root / "pubspec.shorebird-macos.lock").write_text("macos")
        self.execute("macos", mode, prepare, fail=True)
        self.pubspec.write_text(self.pubspec.read_text() + "\ndependency_overrides:\n  http: ^1.0.0\n")
        self.execute("macos", mode, prepare)
        self.assertEqual(yaml.safe_load(self.pubspec.read_text())["dependency_overrides"],
                         {"http": "^1.0.0", "rxdart": "0.27.7"})
        self.assertEqual((self.root / "pubspec.lock").read_text(), "macos")
        self.assertEqual(plistlib.loads((self.root / "nested.entitlements").read_bytes()), original)
        self.assertEqual(plistlib.loads(path.read_bytes()),
                         {**original, "com.apple.security.cs.allow-unsigned-executable-memory": True})
        self.env.update(dict(line.split("=") for line in (self.root / "env").read_text().splitlines()))
        self.assertEqual(self.env["FLUTTER_VERSION"], "3.47.9")

    def test_macos_universal_release_uses_compatible_sdk_and_original_nested_policy(self):
        self.prepare_macos("release")
        self.desktop_baseline("macos", "macos")

    def desktop_baseline(self, platform, manifest):
        build, = self.execute(platform, "release", "Build with Shorebird")
        self.assertEqual(build[:2], ["release", platform])
        for flag in ("--no-pub", "--no-upload", "--patch-signing", "--build-name=1.2.3",
                     "--build-number=" + self.env["BUILD_NUMBER"], "--flutter-version=" + self.env["FLUTTER_VERSION"],
                     "--dart-define=APPFLOWY_SHOREBIRD=true"):
            self.assertIn(flag, build)
        self.assertNotIn("--no-codesign", build)
        self.assertNotIn("--obfuscate", build)
        self.assertFalse(self.summary.exists())
        _, publish = self.execute(platform, "release", "Publish the verified Shorebird baseline")
        self.assertEqual(publish, ["release", "--upload-from", f"build/shorebird/release-{manifest}.json", "--json"])
        self.assertIn("1.2.3+" + self.env["BUILD_NUMBER"], self.summary.read_text())
        self.assert_registration(platform)

    def test_windows_release_uses_x64_manifest(self):
        self.env.update(BUILD_NUMBER="3")
        self.desktop_baseline("windows", "windows-x64")

    def test_windows_launcher_passes_paths_with_spaces_as_single_arguments(self):
        # Exercise the actual Windows launch branch even on the Ubuntu PR runner.
        windows = SimpleNamespace(name="nt", environ={"SHOREBIRD_TOKEN": "sensitive"})
        response = subprocess.CompletedProcess([], 0, b'{"status":"success","data":{"ok":true}}')
        defines = r"--dart-define-from-file=D:\Runner Temp\client-defines.json"
        with patch.object(shorebird, "os", windows), patch.object(shorebird, "Path") as paths, \
                patch.object(subprocess, "run", return_value=response) as run:
            paths.home.return_value = PureWindowsPath(r"C:\Users\Test Account")
            self.assertEqual(shorebird.run_cli("release", "windows", defines), {"ok": True})
        run.assert_called_once_with(
            ["pwsh", "-NoProfile", "-File", r"C:\Users\Test Account\.shorebird\bin\shorebird.ps1",
             "release", "windows", defines, "--json"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=windows.environ)

    def test_linux_release_restores_pdf_assets(self):
        self.env.update(BUILD_NUMBER="4")
        dart = self.root / "dart"
        dart.write_text('#!/bin/sh\necho "$*" >> pdf\n')
        dart.chmod(0o755)
        self.desktop_baseline("linux", "linux")
        self.assertEqual((self.root / "pdf").read_text().splitlines(),
                         ["run pdfrx:remove_wasm_modules", "run pdfrx:remove_wasm_modules --revert"])

    def desktop_patch(self, platform, number):
        self.env.update(BUILD_NUMBER=number)
        check, push = self.execute(platform, "patch", "Build with Shorebird")
        self.assertEqual(check[:-2], push[:-1])
        self.assertEqual(push[:2], ["patch", platform])
        self.assertIn("--release-version=1.2.3+" + number, push)
        self.assertIn("--dart-define=APPFLOWY_SHOREBIRD=true", push)
        self.assertIn("--track=staging", push)
        self.assertNotIn("--no-codesign", push)
        if platform != "macos":
            self.assertIn("--build-name=1.2.3", push)
            self.assertIn("--build-number=" + number, push)

    def test_macos_patch_prepares_the_same_sdk_lock_and_entitlements_as_release(self):
        self.prepare_macos("patch")
        self.desktop_patch("macos", "1.2.3")
        self.assertIn("Flutter `3.47.9`", self.summary.read_text())

    def test_windows_patch_targets_the_exact_baseline(self):
        self.desktop_patch("windows", "3")

    def test_linux_patch_targets_the_exact_baseline(self):
        dart = self.root / "dart"
        dart.write_text("#!/bin/sh\nexit 0\n")
        dart.chmod(0o755)
        self.desktop_patch("linux", "4")

    def test_desktop_patches_skip_packaging_and_credentials(self):
        publish = "Publish the verified Shorebird baseline"
        for platform, check in (("macos", "Archive macOS apps"), ("windows", "Verify packaged Windows PDFs"),
                                ("linux", "Build Linux package (.AppImage)")):
            workflow = steps(platform)
            last = "Seal Linux registration inputs" if platform == "linux" else publish
            self.assertLess(list(workflow).index(check), list(workflow).index(last))
            self.assertEqual(workflow[last]["if"], "env.SHOREBIRD_MODE == 'release'")
            self.assertEqual(workflow["Build with Shorebird"]["if"], "env.SHOREBIRD_MODE != ''")
            for name in list(workflow)[list(workflow).index("Stage desktop application"):]:
                if platform == "linux" and "registration" in name:
                    self.assertEqual(workflow[name]["if"], "env.SHOREBIRD_MODE == 'release'")
                elif name != publish:
                    self.assertIn("env.PACKAGE_APP == 'true'", workflow[name]["if"], name)
        linux = yaml.safe_load((GITHUB / "workflows/linux.yaml").read_text())["jobs"]
        self.assertIn("matrix.arch == 'x86_64'", linux["build"]["env"]["SHOREBIRD_MODE"])
        self.assertIn("""&& '["x86_64"]'""", linux["build"]["strategy"]["matrix"]["arch"])
        for job in ("archive-smoke-test", "deb-install-test", "publish-linux"):
            self.assertIn("inputs.shorebird == '' || inputs.shorebird == 'release'", linux[job]["if"])

    def test_other_audience_cannot_publish_the_manifest(self):
        self.execute("android", "release", "Build AppFlowy")
        self.env.update(INTERNAL_BUILD="0")
        calls = self.execute("android", "release", "Publish the verified Shorebird baseline", fail=True)
        self.assertEqual(len(calls), 1)

    def test_ios_patch_dry_run_has_no_signing_or_upload(self):
        app, check = self.execute("ios", "dry-run")
        self.assertEqual(app, ["api", "GET", "/apps/" + INTERNAL])
        self.assertIn("--dry-run", check)
        self.assertIn("--no-codesign", check)
        self.assertIn("preflight passed", self.summary.read_text())

    def test_ios_registration_reports_the_published_release(self):
        with chdir(self.root), patch.dict(os.environ, self.env):
            shorebird.build_release("ios")
        self.execute("ios", "release", "Publish the verified Shorebird baseline")
        self.assert_registration("ios")

    def test_patch_requires_matching_registered_app_and_platform_before_any_cli_call(self):
        for registration in (None, {}, dict(app_id=PUBLIC, release_ids=RELEASE_IDS),
                             dict(app_id=INTERNAL, release_ids={"android": 157}),
                             dict(app_id=INTERNAL, release_ids={"ios": True})):
            with self.subTest(registration=registration):
                self.env["SHOREBIRD_REGISTRATION"] = json.dumps(registration)
                self.assertFalse(self.execute("ios", "patch", fail=True))
        self.assertFalse((self.root / "shorebird.yaml").exists())

    def test_swapped_platform_ids_block_staging_even_when_version_matches(self):
        ids = dict(android=RELEASE_IDS["ios"], ios=RELEASE_IDS["android"])
        self.env["SHOREBIRD_REGISTRATION"] = json.dumps(dict(app_id=INTERNAL, release_ids=ids))
        check, = self.execute("android", "patch", fail=True)
        self.assertIn("--dry-run", check)
        self.assertFalse(self.summary.exists())

    def test_release_replaced_after_preflight_is_not_reported_as_success(self):
        self.env.update(STAGED='{"release_id": 170}')
        check, push = self.execute("android", "patch", fail=True)
        self.assertIn("--dry-run", check)
        self.assertNotIn("--dry-run", push)
        self.assertFalse(self.summary.exists())

    def test_ios_rejects_automatic_split_debug_info_in_baseline(self):
        with chdir(self.root), patch.dict(os.environ, self.env, CRASH_REPORTING="on"):
            with self.assertRaisesRegex(SystemExit, "split debug info"):
                shorebird.build_release("ios")
        self.assertFalse(self.summary.exists())

    def test_ios_rechecks_the_app_before_publishing(self):
        with chdir(self.root), patch.dict(os.environ, self.env):
            shorebird.build_release("ios")
        self.env["CRASH_REPORTING"] = "on"
        _, app = self.execute("ios", "release", "Publish the verified Shorebird baseline", fail=True)
        self.assertEqual(app, ["api", "GET", "/apps/" + INTERNAL])
        self.assertFalse(self.summary.exists())

    def test_ios_blocks_crash_reporting_enabled_between_patch_builds(self):
        self.env["CRASH_REPORTING"] = "after-check"
        app, check, recheck = self.execute("ios", "patch", fail=True)
        self.assertEqual(app, ["api", "GET", "/apps/" + INTERNAL])
        self.assertEqual(app, recheck)
        self.assertIn("--dry-run", check)
        self.assertFalse(self.summary.exists())

    def test_ios_rejects_malformed_app_metadata(self):
        with patch.dict(os.environ, self.env):
            for data in ({}, {"app_id": PUBLIC}, {"app_id": INTERNAL, "crash_reporting_enabled": "false"}):
                with self.subTest(data=data), patch.object(shorebird, "run_cli", return_value=data):
                    with self.assertRaisesRegex(SystemExit, "Crash Reporting"):
                        shorebird.check_ios_crash_reporting()

    def test_newer_ios_accepts_split_debug_info(self):
        self.env.update(FLUTTER_VERSION="3.50.4", CRASH_REPORTING="on")
        check, push = self.execute("ios", "patch")
        self.assertIn("--split-debug-info=./debug_info", check)
        self.assertIn("--no-codesign", push)
        self.assertIn("--no-pub", push)

    def test_mobile_patch_detects_changed_dependencies_even_when_cli_restores_lockfile(self):
        self.env["CHANGE_PACKAGES"] = "yes"
        check, = self.execute("android", "patch", fail=True)
        self.assertIn("--dry-run", check)
        self.assertIn("dep-2.0.0", self.config.read_text())
        self.assertEqual((self.root / "pubspec.lock").read_text(), "locked")
        self.assertFalse(self.summary.exists())

    def test_missing_verified_packages_stop_before_build(self):
        self.config.unlink()
        self.assertFalse(self.execute("android", "patch", fail=True))

    def test_stages_specific_android_patch_only_after_preflight(self):
        self.env.update(INTERNAL_BUILD="0", BUILD_NUMBER="1671234567",
                        SHOREBIRD_REGISTRATION=json.dumps(dict(app_id=PUBLIC, release_ids={"android": 157})))
        check, push = self.execute("android", "patch")
        self.assertIn("--pub", check)
        self.assertIn("--no-pub", push)
        self.assertEqual(["--no-pub" if a == "--pub" else a for a in check[:-2]], push[:-1])
        self.assertIn("--dry-run", check)
        self.assertEqual(push[:2], ["patch", "android"])
        self.assertIn("--release-version=1.2.3+1671234567", push)
        self.assertIn("--no-link", push)
        self.assertIn("--track=staging", push)
        self.assertIn("--dart-define=APPFLOWY_SHOREBIRD=true", push)
        self.assertNotIn("--allow-", str(push))
        self.assertNotIn("--obfuscate", push)
        self.assertNotIn("--split-debug-info", str(push))
        self.assertIn("patch #19 on staging", self.summary.read_text())
        self.assertIn(f"`{PUBLIC}/157`", self.summary.read_text())

    def test_invalid_configuration_never_invokes_cli(self):
        for overrides in ({"INTERNAL_BUILD": "2"}, {"SHOREBIRD_INTERNAL_APP_ID": PUBLIC}, {"SHOREBIRD_APP_ID": "bad",
                           "INTERNAL_BUILD": "0"}, {"BUILD_NUMBER": "latest"}, {"SHOREBIRD_TOKEN": ""}):
            with self.subTest(overrides=overrides):
                original = self.env
                self.env = dict(original, **overrides)
                self.assertFalse(self.execute("android", "patch", fail=True))
                self.env = original
        self.assertFalse(self.summary.exists())

    def test_failures_and_changes_stop_before_upload(self):
        for overrides in ({"FAIL": "yes"}, {"CHANGE_LOCK": "yes"},
                          {"PREFLIGHT": '{"skipped_native_files": ["binary"]}'},
                          {"PREFLIGHT": '{"release_id": 158.0}'}, {"PREFLIGHT": '{"release_id": null}'},
                          {"PREFLIGHT": '{"asset_count": 1}'}, {"PREFLIGHT": '{"release_version": "2.0.0+1"}'}):
            with self.subTest(overrides=overrides):
                original = self.env
                self.env = dict(original, **overrides)
                _, check = self.execute("ios", "patch", fail=True)
                self.assertIn("--dry-run", check)
                self.assertFalse(self.summary.exists())
                self.env = original
                (self.root / "shorebird.yaml").unlink()
                (self.root / "calls").unlink()
                self.pubspec.write_text(self.pubspec.read_text().replace("    - shorebird.yaml\n", ""))

    def test_patch_handlers_skip_package_signing_and_artifacts(self):
        for platform in ("ios", "android"):
            workflow = steps(platform)
            publish = "Publish the verified Shorebird baseline"
            gates = ["Check release payload"]
            if platform == "android":
                gates.append("Verify Android 16 KB ELF alignment")
            for gate in gates:
                self.assertLess(list(workflow).index(gate), list(workflow).index(publish))
            for name, step in workflow.items():
                if ("signing" in name or "Apple certificate" in name or name.startswith("Rename ")
                        or step.get("uses", "").startswith("actions/upload-artifact") or "to Release" in name):
                    self.assertIn("env.PACKAGE_APP == 'true'", step["if"])
            self.assertEqual(workflow[publish]["if"], "inputs.shorebird == 'release'")


if __name__ == "__main__":
    unittest.main()
