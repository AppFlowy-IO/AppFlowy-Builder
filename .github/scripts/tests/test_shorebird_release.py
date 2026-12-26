"""Exercise release workflow commands with an offline Shorebird CLI."""

from contextlib import chdir, redirect_stdout
import io
import json
import os
from pathlib import Path, PureWindowsPath
import plistlib
import subprocess
import sys
import tempfile
import time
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
REVISION = "c" * 40
NONE = {"releases": []}
BUILD = "Build with Shorebird"
REGISTER = "Publish the verified Shorebird baseline"
CLI = '''
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
with open("calls", "a") as file:
    print(json.dumps(args), file=file)
print("sensitive ::error::private output", file=sys.stderr)
app = os.environ["SHOREBIRD_INTERNAL_APP_ID" if os.environ["INTERNAL_BUILD"] == "1" else "SHOREBIRD_APP_ID"]
assert args[-1] == "--json"
version = os.environ["BUILD_VERSION"] + "+" + os.environ["BUILD_NUMBER"]
ids = json.loads(os.environ["FAKE_RELEASE_IDS"])
result = {"app_id": app}
if args[0] == "releases":
    assert args == ["releases", "list", "--app-id=" + app, "--json"]
    listed = [dict(id=ids[name], app_id=app, version=version, platforms={name: {"status": "active"}},
                   **json.loads(os.getenv("ISSUE", "{}"))) for name in ids]
    result = {"releases": [] if os.environ["SHOREBIRD_MODE"] == "release" else listed}
    print(json.dumps({"status": "success", "data": result}))
    sys.exit(0)
if os.getenv("FAIL"):
    print(os.environ["FAIL"])
    sys.exit(1)
if os.getenv("CHANGE_LOCK"):
    Path("pubspec.lock").write_text("changed")
if args[1] == "--upload-from":
    platform = json.loads(Path(args[2]).read_text())["release_type"]
    result.update(platforms=[platform], releases=[dict(id=ids[platform], app_id=app, version=version,
                                                       **json.loads(os.getenv("ISSUE", "{}")))])
elif args[0] == "release":
    platform = args[1]
    target = "windows-x64" if platform == "windows" else platform
    manifest = Path("build/shorebird") / f"release-{target}.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps(dict(app_id=app, release_type=platform, release_version=version,
                            flutter_version=os.environ["FLUTTER_VERSION"], flutter_revision="c" * 40,
                            patch_signing={"mode": "managed"})))
    result.update(manifests=[dict(platform=platform, release_version=version, path=str(manifest.absolute()))])
else:
    assert os.environ["GIT_CEILING_DIRECTORIES"] == str(Path.cwd().parent)
    target = dict(platform=args[1], release_version=version, release_id=ids[args[1]])
    if "--dry-run" in args:
        # Like the real patch CLI, resolve the packages again but leave
        # pubspec.lock as it was.
        assert "--pub" in args
        config = Path(".dart_tool/package_config.json")
        for old, new in json.loads(os.getenv("RESOLVED", "{}")).items():
            config.write_text(config.read_text().replace(old, new))
        result.update(target, dry_run=True)
        result.update(json.loads(os.getenv("PREFLIGHT", "{}")))
    else:
        target.update(json.loads(os.getenv("STAGED", "{}")))
        result.update(track=os.getenv("TRACK", "staging"), patches=[dict(target, patch_number=19)])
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
        # A Mac would report the Xcode it really has.
        for name, source in (("shorebird", CLI), ("xcodebuild", 'print("Xcode 26.6\\nBuild version 17F113")')):
            tool = self.root / name
            tool.write_text("#!" + sys.executable + " -I\n" + source)
            tool.chmod(0o755)
        self.summary = self.root / "summary"
        self.output = self.root / "output"
        self.env = dict(os.environ, GITHUB_WORKSPACE=str(GITHUB.parent), RUNNER_TEMP=str(self.root),
                        PATH=str(self.root) + os.pathsep + os.environ["PATH"], GITHUB_STEP_SUMMARY=str(self.summary),
                        GITHUB_OUTPUT=str(self.output), FAKE_RELEASE_IDS=json.dumps(RELEASE_IDS),
                        SHOREBIRD_REGISTRATION=json.dumps(dict(app_id=INTERNAL, release_ids=RELEASE_IDS)),
                        INTERNAL_BUILD="1", SHOREBIRD_APP_ID=PUBLIC, SHOREBIRD_INTERNAL_APP_ID=INTERNAL,
                        RELEASE_BUNDLE="a" * 40 + "-" + "b" * 64, FLUTTER_VERSION="3.50.4", BUILD_TYPE="both",
                        BUILD_VERSION="1.2.3", BUILD_NUMBER="1", SHOREBIRD_TOKEN="sensitive")
        self.pubspec = self.root / "pubspec.yaml"
        self.pubspec.write_text("name: fixture\nflutter:\n  generate: true\n\n  assets:\n    - assets/\n")
        (self.root / "pubspec.lock").write_text("locked")
        self.config = self.root / ".dart_tool/package_config.json"
        self.config.parent.mkdir()
        self.config.write_text(json.dumps(dict(configVersion=2, flutterRoot="file:///flutter/111", packages=[
            dict(name="fixture", rootUri="../"), dict(name="dep", rootUri="file:///pub/dep-1.0.0"),
            dict(name="flutter", rootUri="file:///flutter/111/packages/flutter")])))

    def execute(self, platform, mode, step=None, fail=False):
        if not step:
            step = "Check or stage a Shorebird patch" if platform in ("android", "ios") else BUILD
        delayed = platform == "linux" and step == REGISTER
        command = steps(platform, "register-linux" if delayed else None)[step]["run"]
        # The Windows Shorebird steps are single Python invocations. Use the
        # equivalent bash environment reference on these Unix test hosts.
        if platform == "windows":
            command = command.replace("$env:GITHUB_WORKSPACE", "$GITHUB_WORKSPACE")
        result = subprocess.run(["bash", "-eo", "pipefail", "-c", command], cwd=self.root,
                                env=dict(self.env, SHOREBIRD_MODE=mode), capture_output=True, text=True)
        self.log = result.stdout + result.stderr
        self.assertNotIn("sensitive", self.log)
        self.assertEqual(result.returncode == 0, not fail, self.log)
        path = self.root / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_apk_and_aab_built_together_then_publish_only_the_manifest(self):
        self.env.update(FLUTTER_VERSION="3.44.9")
        listed, build = self.execute("android", "release", "Build AppFlowy")
        self.assertEqual(listed, ["releases", "list", "--app-id=" + INTERNAL, "--json"])
        self.assertFalse(self.summary.exists())
        self.assertEqual(build[:2], ["release", "android"])
        for flag in ("--no-upload", "--artifact=apk", "--pub", "--target-platform=android-arm64",
                     "--build-name=1.2.3", "--build-number=1", "--flutter-version=3.44.9",
                     "--patch-signing", "--dart-define=APPFLOWY_SHOREBIRD=true", "--no-tree-shake-icons"):
            self.assertIn(flag, build)
        self.assert_client_defines(build)
        self.assertNotIn("--obfuscate", build)
        self.assertNotIn("--split-debug-info", str(build))
        self.assertEqual(yaml.safe_load(self.pubspec.read_text())["flutter"]["assets"], ["shorebird.yaml", "assets/"])
        config = yaml.safe_load((self.root / "shorebird.yaml").read_text())
        self.assertEqual(config["app_id"], INTERNAL)
        self.assertFalse(config["auto_update"])
        self.assertEqual(config["patch_verification"], "strict")
        self.assertEqual(config["assets"]["max_size_bytes"], 0)
        *_, relisted, publish = self.execute("android", "release", REGISTER)
        self.assertEqual(relisted, listed)
        self.assertEqual(publish, ["release", "--upload-from", "build/shorebird/release-android.json", "--json"])
        self.assertIn("1.2.3+1", self.summary.read_text())
        self.assertIn(f"Flutter `3.44.9` (`{REVISION}`)", self.summary.read_text())
        self.assertNotIn("Xcode", self.summary.read_text())
        self.assertIn("a" * 40, self.summary.read_text())
        self.assert_registration("android")

    def assert_client_defines(self, args):
        # PowerShell would split --name=D:\path at the drive colon.
        self.assertEqual(args[args.index("--dart-define-from-file") + 1], f"{self.root}/client-defines.json")
        self.assertNotIn("--dart-define-from-file=", str(args))

    def assert_registration(self, platform):
        key, value = self.output.read_text().strip().split("=", 1)
        self.assertEqual(key, "registration")
        self.assertNotIn(" ", value)
        self.assertEqual(json.loads(value), dict(app_id=INTERNAL, release_id=RELEASE_IDS[platform],
                                                 version="1.2.3+" + self.env["BUILD_NUMBER"],
                                                 platform=platform, source="a" * 40))

    def test_invalid_published_release_never_produces_registration(self):
        self.execute("android", "release", "Build AppFlowy")
        release = dict(id=157, app_id=INTERNAL, version="1.2.3+1")
        response = dict(app_id=INTERNAL, platforms=["android"], releases=[release])
        wrong = [{**response, "releases": [{**release, **fields}]} for fields in (
            {"id": None}, {"id": True}, {"id": "157"}, {"id": 0}, {"id": 1.5},
            {"app_id": PUBLIC}, {"version": "1.2.3+2"})]
        wrong += [{**response, **fields} for fields in (
            {"app_id": PUBLIC}, {"platforms": ["ios"]}, {"platforms": ["android", "ios"]}, {"platforms": None},
            {"releases": []}, {"releases": [release, release]})]
        with chdir(self.root), patch.dict(os.environ, self.env):
            for result in wrong:
                with self.subTest(result=result), patch.object(shorebird, "run_cli", side_effect=[NONE, result]):
                    with self.assertRaises(SystemExit):
                        shorebird.publish_release("android")
                    self.assertFalse(self.output.exists())
                    self.assertFalse(self.summary.exists())

    def test_android_obfuscation_starts_with_the_first_compatible_flutter(self):
        self.env.update(BUILD_TYPE="appbundle")
        _, build = self.execute("android", "release", "Build AppFlowy")
        self.assertIn("--obfuscate", build)
        self.assertIn("--split-debug-info=./debug_info", build)
        self.assertIn("--artifact=aab", build)
        with patch.dict(os.environ, self.env, FLUTTER_VERSION="3.50.3"):
            self.assertNotIn("--obfuscate", shorebird.build_flags("android", release=True))

    def prepare(self, platform, mode, fail=False):
        self.env.update(GITHUB_ENV=str(self.root / "env"))
        name = {"ios": "iOS", "macos": "macOS"}.get(platform, platform.title())
        self.execute(platform, mode, f"Prepare {name} Shorebird build", fail=fail)

    def test_prepare_selects_the_shorebird_sdk_and_lockfile_or_changes_nothing(self):
        fvmrc, lock = self.root / ".fvmrc", self.root / "pubspec.shorebird.lock"
        pubspec = self.pubspec.read_text()
        lock.write_text("shorebird")
        for config in (None, "[]", '{"flutter": "3.50.4"}', '{"flavors": {"shorebird": 3}}',
                       '{"flavors": {"shorebird": "3.50.3"}}', '{"flavors": {"shorebird": "3.50.4\\nX=1"}}'):
            if config:
                fvmrc.write_text(config)
            with self.subTest(config=config):
                self.prepare("ios", "release", fail=True)
        fvmrc.write_text('{"flutter": "3.44.9", "flavors": {"shorebird": "3.50.4"}}')
        lock.unlink()
        self.prepare("ios", "release", fail=True)
        self.assertIn("::error::The verified project has no pubspec.shorebird.lock", self.log)
        self.assertEqual((self.root / "pubspec.lock").read_text(), "locked")
        self.assertFalse((self.root / "env").exists())
        for platform in ("ios", "windows", "linux"):
            for mode in ("release", "dry-run", "patch"):
                with self.subTest(platform=platform, mode=mode):
                    lock.write_text(platform + mode)
                    self.prepare(platform, mode)
                    self.assertEqual((self.root / "pubspec.lock").read_text(), platform + mode)
                    self.assertFalse(lock.exists())
                    self.assertEqual((self.root / "env").read_text(), "FLUTTER_VERSION=3.50.4\n")
                    (self.root / "env").unlink()
        self.assertEqual(self.pubspec.read_text(), pubspec)
        self.assertFalse((self.root / "calls").exists())

    def test_every_platform_but_android_prepares_before_installing_the_sdk(self):
        for platform in ("ios", "macos", "windows", "linux"):
            names = list(steps(platform))
            prepare, = [name for name in names if name.startswith("Prepare ") and name.endswith(" Shorebird build")]
            with self.subTest(platform=platform):
                self.assertLess(names.index("Configure release"), names.index(prepare))
                self.assertLess(names.index(prepare), names.index("Install Shorebird and its pinned Flutter SDK"))
                self.assertEqual(steps(platform)[prepare]["if"], "inputs.shorebird != ''" if platform == "ios"
                                 else "env.SHOREBIRD_MODE != ''")
        self.assertNotIn(" prepare", str(steps("android")))
        script = [sys.executable, "-I", "-B", str(GITHUB / "scripts/shorebird.py"), "android", "prepare"]
        result = subprocess.run(script, env=dict(self.env, SHOREBIRD_MODE="release"), capture_output=True, text=True)
        self.assertIn("Unknown Shorebird operation", result.stderr)

    def prepare_macos(self, mode):
        self.env.update(BUILD_NUMBER="1.2.3")
        (self.root / ".fvmrc").write_text('{"flutter": "3.44.9", "flavors": {"shorebird": "3.50.4"}}')
        (self.root / "pubspec.shorebird.lock").write_text("shorebird")
        path = self.root / "macos/Runner/Release.entitlements"
        path.parent.mkdir(parents=True)
        path.write_bytes(plistlib.dumps({"com.apple.security.device.microphone": True}))
        self.prepare("macos", mode, fail=True)
        self.assertEqual((self.root / "pubspec.lock").read_text(), "locked")
        original = {"com.apple.security.network.client": True, "com.apple.security.device.microphone": True}
        path.write_bytes(plistlib.dumps(original))
        self.prepare("macos", mode)
        self.assertEqual((self.root / "pubspec.lock").read_text(), "shorebird")
        self.assertEqual(plistlib.loads((self.root / "nested.entitlements").read_bytes()), original)
        self.assertEqual(plistlib.loads(path.read_bytes()),
                         {**original, "com.apple.security.cs.allow-unsigned-executable-memory": True})
        self.assertEqual((self.root / "env").read_text(), "FLUTTER_VERSION=3.50.4\n")

    def test_macos_universal_release_uses_compatible_sdk_and_original_nested_policy(self):
        self.prepare_macos("release")
        self.desktop_baseline("macos", "macos")
        self.assertIn("Xcode 26.6 ·", self.summary.read_text())

    def desktop_baseline(self, platform, manifest):
        listed, build = self.execute(platform, "release", BUILD)
        self.assertEqual(listed, ["releases", "list", "--app-id=" + INTERNAL, "--json"])
        self.assertEqual(build[:2], ["release", platform])
        for flag in ("--pub", "--no-upload", "--patch-signing", "--build-name=1.2.3",
                     "--build-number=" + self.env["BUILD_NUMBER"], "--flutter-version=" + self.env["FLUTTER_VERSION"],
                     "--dart-define=APPFLOWY_SHOREBIRD=true", "--no-tree-shake-icons"):
            self.assertIn(flag, build)
        self.assert_client_defines(build)
        self.assertNotIn("--no-codesign", build)
        self.assertNotIn("--obfuscate", build)
        self.assertFalse(self.summary.exists())
        *_, relisted, publish = self.execute(platform, "release", REGISTER)
        self.assertEqual(relisted, listed)
        self.assertEqual(publish, ["release", "--upload-from", f"build/shorebird/release-{manifest}.json", "--json"])
        self.assertIn("1.2.3+" + self.env["BUILD_NUMBER"], self.summary.read_text())
        self.assert_registration(platform)

    def test_windows_release_uses_x64_manifest(self):
        self.env.update(BUILD_NUMBER="3")
        self.desktop_baseline("windows", "windows-x64")

    def test_windows_launcher_passes_paths_with_spaces_as_single_arguments(self):
        # Exercise the actual Windows launch branch even on the Ubuntu PR runner.
        windows = SimpleNamespace(name="nt", environ={"SHOREBIRD_TOKEN": "sensitive"})
        response = b'{"status":"success","data":{"ok":true}}'
        defines = ["--dart-define-from-file", r"D:\Runner Temp\client-defines.json"]
        with patch.object(shorebird, "os", windows), patch.object(shorebird, "Path") as paths, \
                patch.object(subprocess, "Popen") as start:
            process = start.return_value.__enter__.return_value
            process.returncode, process.communicate.return_value = 0, (response, None)
            paths.home.return_value = PureWindowsPath(r"C:\Users\Test Account")
            self.assertEqual(shorebird.run_cli("release", "windows", *defines), {"ok": True})
        start.assert_called_once_with(
            ["pwsh", "-NoProfile", "-File", r"C:\Users\Test Account\.shorebird\bin\shorebird.ps1",
             "release", "windows", *defines, "--json"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=windows.environ)
        process.communicate.assert_called_once_with(timeout=300)

    def test_windows_time_limit_also_ends_the_cli_behind_the_launcher(self):
        # Like PowerShell, this launcher waits for a child that holds its output.
        # Without the real taskkill, end the child and the launcher by hand.
        for name, script in (("pwsh", 'sleep 60 &\necho $! > "$CHILD"\nwait\n'),
                             ("taskkill", '[ "$*" = "/T /F /PID $4" ] && kill -9 "$(cat "$CHILD")" "$4"\n')):
            (self.root / name).write_text("#!/bin/sh\n" + script)
            (self.root / name).chmod(0o755)
        child = self.root / "child"
        started = time.monotonic()
        with patch.dict(os.environ, self.env, CHILD=str(child)), \
                patch.object(shorebird, "os", SimpleNamespace(name="nt", environ=os.environ)):
            with self.assertRaisesRegex(shorebird.CommandFailed, "did not finish within"):
                shorebird.run_cli("releases", "list", timeout=2)
        self.assertLess(time.monotonic() - started, 30)
        with self.assertRaises(ProcessLookupError):
            for _ in range(50):
                os.kill(int(child.read_text()), 0)
                time.sleep(0.1)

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
        listed, check, push = self.execute(platform, "patch", BUILD)
        self.assertEqual(listed, ["releases", "list", "--app-id=" + INTERNAL, "--json"])
        self.assert_same_build(check, push)
        self.assertEqual(push[:2], ["patch", platform])
        self.assertIn("--release-version=1.2.3+" + number, push)
        self.assertIn("--dart-define=APPFLOWY_SHOREBIRD=true", push)
        self.assertIn("--no-tree-shake-icons", push)
        self.assert_client_defines(push)
        self.assertIn("--track=staging", push)
        self.assertNotIn("--no-codesign", push)
        if platform != "macos":
            self.assertIn("--build-name=1.2.3", push)
            self.assertIn("--build-number=" + number, push)

    def test_macos_patch_prepares_the_same_sdk_lock_and_entitlements_as_release(self):
        self.prepare_macos("patch")
        self.desktop_patch("macos", "1.2.3")
        self.assertIn("Flutter `3.50.4` · Xcode 26.6 ·", self.summary.read_text())

    def test_windows_patch_targets_the_exact_baseline(self):
        self.desktop_patch("windows", "3")

    def test_linux_patch_targets_the_exact_baseline(self):
        dart = self.root / "dart"
        dart.write_text("#!/bin/sh\nexit 0\n")
        dart.chmod(0o755)
        self.desktop_patch("linux", "4")

    def test_desktop_patches_skip_packaging_and_credentials(self):
        for platform, check in (("macos", "Archive macOS apps"), ("windows", "Verify packaged Windows PDFs"),
                                ("linux", "Build Linux package (.AppImage)")):
            workflow = steps(platform)
            last = "Seal Linux registration inputs" if platform == "linux" else REGISTER
            self.assertLess(list(workflow).index(check), list(workflow).index(last))
            self.assertEqual(workflow[last]["if"], "env.SHOREBIRD_MODE == 'release'")
            self.assertEqual(workflow[BUILD]["if"], "env.SHOREBIRD_MODE != ''")
            for name in list(workflow)[list(workflow).index("Stage desktop application"):]:
                if platform == "linux" and "registration" in name:
                    self.assertEqual(workflow[name]["if"], "env.SHOREBIRD_MODE == 'release'")
                elif name in (REGISTER, "Wait for every selected platform", "Check that the app starts and stays open"):
                    self.assertEqual(workflow[name]["if"], "env.SHOREBIRD_MODE == 'release'")
                else:
                    self.assertIn("env.PACKAGE_APP == 'true'", workflow[name]["if"], name)
        linux = yaml.safe_load((GITHUB / "workflows/linux.yaml").read_text())["jobs"]
        self.assertIn("matrix.arch == 'x86_64'", linux["build"]["env"]["SHOREBIRD_MODE"])
        self.assertIn("""&& '["x86_64"]'""", linux["build"]["strategy"]["matrix"]["arch"])
        for job in ("archive-smoke-test", "deb-install-test", "publish-linux"):
            self.assertIn("inputs.shorebird == '' || inputs.shorebird == 'release'", linux[job]["if"])

    def test_other_audience_cannot_publish_the_manifest(self):
        calls = self.execute("android", "release", "Build AppFlowy")
        self.env.update(INTERNAL_BUILD="0")
        self.assertEqual(self.execute("android", "release", REGISTER, fail=True), calls)

    def test_ios_patch_dry_run_has_no_signing_or_upload(self):
        _, check = self.execute("ios", "dry-run")
        self.assertIn("--dry-run", check)
        self.assertIn("--no-codesign", check)
        self.assertIn("preflight passed", self.summary.read_text())

    def test_ios_registration_reports_the_published_release(self):
        with chdir(self.root), patch.dict(os.environ, self.env):
            os.environ["SHOREBIRD_MODE"] = "release"
            shorebird.build_release("ios")
        self.execute("ios", "release", REGISTER)
        self.assert_registration("ios")
        self.assertIn(f"Flutter `3.50.4` (`{REVISION}`) · Xcode 26.6 ·", self.summary.read_text())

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
        listed, = self.execute("android", "patch", fail=True)
        self.assertEqual(listed[:2], ["releases", "list"])
        self.assertIn("no active release that matches the shipped binary", self.log)
        self.assertFalse(self.summary.exists())

    def test_release_replaced_after_preflight_is_not_reported_as_success(self):
        for wrong in ({"STAGED": '{"release_id": 170}'}, {"STAGED": '{"platform": "ios"}'}, {"TRACK": "stable"}):
            with self.subTest(wrong=wrong):
                *_, check, push = self.attempt("android", "patch", **wrong)
                self.assertIn("--dry-run", check)
                self.assertNotIn("--dry-run", push)
                self.assertFalse(self.summary.exists())

    def test_ios_patch_uses_the_release_symbols_without_signing(self):
        _, check, push = self.execute("ios", "patch")
        self.assertIn("--split-debug-info=./debug_info", check)
        self.assertIn("--no-tree-shake-icons", push)
        self.assert_client_defines(push)
        self.assertIn("--no-codesign", push)
        self.assertIn("--no-pub", push)

    def test_missing_symbols_fail_neither_a_staged_patch_nor_a_waiting_release(self):
        for platform in ("android", "ios"):
            found = list(steps(platform).items())
            names = [name for name, _ in found]
            staged = names.index("Check or stage a Shorebird patch")
            after = found[staged + 1:names.index("Wait for every selected platform")]
            optional = {name: step for name, step in after if "steps.symbols" in str(step.get("if"))}
            self.assertEqual(list(optional), ["Setup Sentry CLI", "Upload symbols to Sentry"])
            for step in optional.values():
                self.assertEqual(step["continue-on-error"], "${{ inputs.shorebird != '' }}")
            # Nothing else runs after a patch was staged.
            others = {name for name, step in after if "env.PACKAGE_APP == 'true'" not in str(step.get("if"))}
            self.assertEqual(others - optional.keys(), {"Check for direct symbol upload"})

    def assert_same_build(self, check, push):
        """The preflight resolves the packages, and staging builds with exactly those."""
        self.assertEqual(check[-2:], ["--dry-run", "--json"])
        self.assertIn("--pub", check)
        self.assertIn("--no-pub", push)
        self.assertEqual(["--no-pub" if a == "--pub" else a for a in check[:-2]], push[:-1])

    def test_patch_detects_changed_dependencies_even_when_cli_restores_lockfile(self):
        resolved = self.config.read_text()
        for platform, change in (("android", {"dep-1.0.0": "dep-2.0.0"}), ("macos", {"dep-1.0.0": "dep-2.0.0"}),
                                 ("ios", {"/pub/dep-1.0.0": "/flutter/111/packages/dep"}),
                                 ("android", {'"dep"': '"other"'}), ("ios", {"/packages/flutter": "/packages/other"})):
            with self.subTest(platform=platform, change=change):
                _, check = self.attempt(platform, "patch", RESOLVED=json.dumps(change))
                self.assertIn("--dry-run", check)
                self.assertIn("changed the verified dependency resolution", self.log)
                self.assertNotEqual(self.config.read_text(), resolved)
                self.assertEqual((self.root / "pubspec.lock").read_text(), "locked")
                self.assertFalse(self.summary.exists())
                self.config.write_text(resolved)

    def test_patch_accepts_the_same_flutter_version_from_another_revision(self):
        # Shorebird can rebuild a version in place. A patch then uses the
        # release's own revision, not the one this job installed.
        resolved = self.config.read_text()
        for platform in ("android", "ios", "macos", "windows"):
            with self.subTest(platform=platform):
                self.attempt(platform, "patch", fail=False, RESOLVED='{"/flutter/111": "/flutter/222"}')
                self.assertIn("file:///flutter/222/packages/flutter", self.config.read_text())
                self.assertIn("patch #19 on staging", self.summary.read_text())
                self.config.write_text(resolved)
                self.summary.unlink()

    def test_missing_verified_packages_stop_before_build(self):
        self.config.unlink()
        listed, = self.execute("android", "patch", fail=True)
        self.assertEqual(listed[:2], ["releases", "list"])

    def test_stages_specific_android_patch_only_after_preflight(self):
        self.env.update(INTERNAL_BUILD="0", BUILD_NUMBER="1671234567", FLUTTER_VERSION="3.44.9",
                        SHOREBIRD_REGISTRATION=json.dumps(dict(app_id=PUBLIC, release_ids={"android": 157})))
        _, check, push = self.execute("android", "patch")
        self.assert_same_build(check, push)
        self.assertEqual(push[:2], ["patch", "android"])
        self.assertIn("--release-version=1.2.3+1671234567", push)
        self.assertIn("--no-link", push)
        self.assertIn("--track=staging", push)
        self.assertIn("--dart-define=APPFLOWY_SHOREBIRD=true", push)
        self.assertIn("--no-tree-shake-icons", push)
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

    def attempt(self, platform, mode, fail=True, **overrides):
        """Run one patch and put the project back as it was."""
        original, pubspec = self.env, self.pubspec.read_text()
        self.env = dict(original, **overrides)
        try:
            return self.execute(platform, mode, fail=fail)
        finally:
            self.env = original
            self.pubspec.write_text(pubspec)
            for name in ("shorebird.yaml", "calls"):
                (self.root / name).unlink(missing_ok=True)

    def test_failures_and_changes_stop_before_upload(self):
        for overrides in ({"FAIL": "sensitive output"}, {"CHANGE_LOCK": "yes"},
                          {"PREFLIGHT": '{"app_id": "' + PUBLIC + '"}'}, {"PREFLIGHT": '{"platform": "android"}'},
                          {"PREFLIGHT": '{"release_id": 158.0}'}, {"PREFLIGHT": '{"release_id": null}'},
                          {"PREFLIGHT": '{"dry_run": false}'}, {"PREFLIGHT": '{"dry_run": null}'},
                          {"PREFLIGHT": '{"asset_count": 1}'}, {"PREFLIGHT": '{"release_version": "2.0.0+1"}'},
                          {"PREFLIGHT": '{"skipped_native_files": ["binary"]}'},
                          {"PREFLIGHT": '{"assets": [{"key": "FontManifest.json", "change": "changed"}]}'},
                          {"PREFLIGHT": '{"ignored_assets": [{"key": "sounds/bell.mp3", "size": 7}]}'}):
            with self.subTest(overrides=overrides):
                _, check = self.attempt("ios", "patch", **overrides)
                self.assertIn("--dry-run", check)
                self.assertFalse(self.summary.exists())

    def test_changed_files_are_named_only_when_the_name_is_safe(self):
        preflight = dict(skipped_native_files=dict(added=["Frameworks/New.framework/New"], removed=[],
                                                   changed=["Runner", "bad::error::name", "bad\nname", 7]),
                         assets=[dict(key="fonts/Material Icons.otf", change="changed")],
                         ignored_assets=[dict(key=f"images/{number}.png", size=1) for number in range(9)])
        self.attempt("ios", "patch", PREFLIGHT=json.dumps(preflight))
        self.assertIn("differ from the release: Frameworks/New.framework/New, Runner, fonts/Material Icons.otf, "
                      "images/0.png, ", self.log)
        self.assertIn("compare the Xcode and SDK versions", self.log)
        self.assertIn("images/6.png", self.log)
        self.assertNotIn("images/7.png", self.log)
        self.assertNotIn("bad", self.log)
        self.attempt("ios", "patch", PREFLIGHT='{"asset_count": 1}')
        self.assertNotIn("differ from the release", self.log)

    def test_apple_patches_report_and_require_enough_compiled_code(self):
        _, check, push = self.attempt("ios", "patch", fail=False, PREFLIGHT='{"link_percentage": 97.46}')
        self.assertEqual(self.summary.read_text().count("97.4% runs as compiled code"), 1)
        self.summary.unlink()
        self.attempt("ios", "dry-run", fail=False, PREFLIGHT='{"link_percentage": 60}',
                     SHOREBIRD_MIN_LINK_PERCENTAGE="60")
        self.assertIn("60.0% runs as compiled code", self.summary.read_text())
        self.summary.unlink()
        for mode in ("dry-run", "patch"):
            with self.subTest(mode=mode):
                calls = self.attempt("ios", mode, PREFLIGHT='{"link_percentage": 89.96}')
                self.assertEqual(calls[1:], [check])
                self.assertIn("Only 89.9%", self.log)
                self.assertIn("SHOREBIRD_MIN_LINK_PERCENTAGE asks for 90%", self.log)
        for value in ("95", True, -1, 100.1, float("nan")):
            with self.subTest(value=value):
                self.attempt("ios", "patch", PREFLIGHT=json.dumps({"link_percentage": value}))
                self.assertIn("invalid link percentage", self.log)
        for minimum in ("19", "101", "90.5", "-90", "090", "most"):
            with self.subTest(minimum=minimum):
                self.assertFalse(self.attempt("ios", "patch", SHOREBIRD_MIN_LINK_PERCENTAGE=minimum))
                self.assertIn("from 20 to 100", self.log)
        self.assertFalse(self.summary.exists())
        for platform in ("ios", "macos"):
            workflow = yaml.safe_load((GITHUB / f"workflows/{platform}.yaml").read_text())
            job, = workflow["jobs"].values()
            self.assertEqual(job["env"]["SHOREBIRD_MIN_LINK_PERCENTAGE"], "${{ vars.SHOREBIRD_MIN_LINK_PERCENTAGE }}")

    def test_known_flutter_problem_is_shown_after_registering_and_before_staging(self):
        issue = json.dumps(dict(flutter_revision_issue=dict(summary="sensitive", fixed_in_version="3.50.6")))
        self.attempt("ios", "patch", ISSUE=issue, PREFLIGHT='{"asset_count": 1}')
        self.assertIn("::warning::Shorebird lists a known problem", self.log)
        self.env.update(ISSUE=issue)
        self.execute("android", "release", "Build AppFlowy")
        self.execute("android", "release", REGISTER)
        self.assertIn("Flutter 3.50.6 or newer", self.log)
        self.assert_registration("android")
        for issue, expected in ((None, None), ("sensitive", None), ({"platforms": ["ios"]}, None),
                                ({"platforms": ["ios", "android"]}, "once it is fixed"), ({}, "once it is fixed"),
                                ({"fixed_in_version": "3.50.6 ::error::sensitive"}, "once it is fixed"),
                                ({"fixed_in_version": "3.50.6"}, "Flutter 3.50.6 or newer")):
            with self.subTest(issue=issue):
                warning = shorebird.flutter_warning({"platforms": {"android": {}}, "flutter_revision_issue": issue})
                self.assertIn(expected, warning) if expected else self.assertIsNone(warning)
                self.assertNotIn("sensitive", str(warning))

    def test_old_flutter_is_refused_before_any_cli_call(self):
        self.env.update(FLUTTER_VERSION="3.50.3")
        operations = dict(build=shorebird.build_release, publish=shorebird.publish_release,
                          patch=lambda platform: shorebird.patch(platform, dry_run=False))
        with chdir(self.root), patch.dict(os.environ, self.env), patch.object(shorebird, "run_cli") as cli:
            for platform in ("ios", "macos", "windows", "linux"):
                for name, operation in operations.items():
                    with self.subTest(platform=platform, operation=name):
                        with self.assertRaisesRegex(SystemExit, "Flutter 3.50.4 or newer"):
                            operation(platform)
        cli.assert_not_called()
        self.assertFalse((self.root / "shorebird.yaml").exists())

    def windows_baseline(self):
        """Build the Windows baseline in process and return its manifest."""
        self.env.update(BUILD_NUMBER="3", SHOREBIRD_MODE="release")
        self.enterContext(chdir(self.root))
        self.enterContext(patch.dict(os.environ, self.env))
        shorebird.build_release("windows")
        return self.root / "build/shorebird/release-windows-x64.json"

    def test_every_manifest_field_is_checked_before_uploading(self):
        path = self.windows_baseline()
        good = json.loads(path.read_text())
        with patch.object(shorebird, "run_cli") as cli:
            for field, value in (("app_id", PUBLIC), ("release_type", "linux"), ("release_version", "1.2.3+4"),
                                 ("flutter_version", "3.50.5"), ("flutter_revision", "c" * 39),
                                 ("flutter_revision", None), ("patch_signing", {"mode": "none"}),
                                 ("patch_signing", {}), ("patch_signing", None)):
                with self.subTest(field=field, value=value):
                    path.write_text(json.dumps({**good, field: value}))
                    with self.assertRaisesRegex(SystemExit, "Invalid Shorebird release manifest"):
                        shorebird.publish_release("windows")
            path.write_text(json.dumps(good))
            path.rename(self.root / "moved.json")
            path.symlink_to(self.root / "moved.json")
            with self.assertRaisesRegex(SystemExit, "Invalid Shorebird release manifest"):
                shorebird.publish_release("windows")
        cli.assert_not_called()

    def test_build_result_must_name_this_app_platform_and_manifest(self):
        self.env.update(BUILD_NUMBER="3", SHOREBIRD_MODE="release")
        built = dict(platform="windows", release_version="1.2.3+3",
                     path=str(self.root / "build/shorebird/release-windows-x64.json"))
        good = dict(app_id=INTERNAL, manifests=[built])
        with chdir(self.root), patch.dict(os.environ, self.env), patch.object(shorebird, "configure"):
            with patch.object(shorebird, "run_cli", side_effect=[NONE, good]):
                shorebird.build_release("windows")
            for result in ({**good, "app_id": PUBLIC}, {**good, "manifests": []}, {**good, "manifests": [built, built]},
                           *({**good, "manifests": [{**built, **fields}]} for fields in (
                               {"platform": "linux"}, {"release_version": "1.2.3+4"}, {"path": None},
                               {"path": str(self.root / "build/shorebird/release-windows.json")}))):
                with self.subTest(result=result), patch.object(shorebird, "run_cli", side_effect=[NONE, result]):
                    with self.assertRaises(SystemExit):
                        shorebird.build_release("windows")

    def listed(self, platform="windows", status="active", **fields):
        return {"releases": [dict(id=RELEASE_IDS["windows"], app_id=INTERNAL, version="1.2.3+3",
                                  platforms={platform: {"status": status}}, **fields)]}

    def test_registered_version_stops_before_building_and_before_uploading(self):
        self.windows_baseline()
        for operation in (shorebird.build_release, shorebird.publish_release):
            with self.subTest(operation=operation), \
                    patch.object(shorebird, "run_cli", return_value=self.listed()) as cli:
                with self.assertRaisesRegex(SystemExit, "already registered.*only if nobody received the build"):
                    operation("windows")
                cli.assert_called_once_with("releases", "list", "--app-id=" + INTERNAL, timeout=900)
        self.assertFalse(self.output.exists())

    def test_only_this_version_and_platform_count_as_registered(self):
        self.env.update(BUILD_NUMBER="3")
        with patch.dict(os.environ, self.env):
            other = self.listed()
            other["releases"][0]["version"] = "1.2.4+3"
            for data in (NONE, self.listed("ios"), self.listed(status="draft"), other):
                with self.subTest(data=data), patch.object(shorebird, "run_cli", return_value=data):
                    self.assertIsNone(shorebird.active_release("windows"))
            for data in ({}, {"releases": None}, {"releases": ["1.2.3+3"]}, {"releases": [{"version": "1.2.3+3"}]},
                         {"releases": [{"version": "1.2.3+3", "platforms": ["windows"]}]}):
                with self.subTest(data=data), patch.object(shorebird, "run_cli", return_value=data):
                    with self.assertRaisesRegex(SystemExit, "Unexpected list of releases"):
                        shorebird.active_release("windows")

    def publish(self, *replies, operation=shorebird.publish_release):
        """Publish with scripted replies. Record the commands and the pauses between them."""
        with patch.object(shorebird, "run_cli", side_effect=replies) as cli, \
                patch.object(shorebird.time, "sleep") as sleep, redirect_stdout(io.StringIO()):
            try:
                operation("windows")
            finally:
                self.commands = [call.args[0] for call in cli.call_args_list]
                self.pauses = [call.args[0] for call in sleep.call_args_list]

    def test_unfinished_upload_is_repeated_unless_the_release_became_active(self):
        self.windows_baseline()
        failed, lost = shorebird.CommandFailed("::error::fixture"), shorebird.CommandFailed("lookup")
        uploaded = dict(app_id=INTERNAL, platforms=["windows"], releases=self.listed()["releases"])
        self.publish(NONE, failed, NONE, failed, lost, lost, lost, uploaded)
        self.assertEqual(self.commands, ["releases", "release", "releases", "release", *["releases"] * 3, "release"])
        self.assertEqual(self.pauses, [30, 30, 60, 60])
        self.assert_registration("windows")
        self.output.unlink()
        # The upload went through, although its answer was lost.
        self.publish(NONE, failed, self.listed())
        self.assertEqual((self.commands, self.pauses), (["releases", "release", "releases"], []))
        self.assert_registration("windows")
        self.output.unlink()
        self.summary.unlink()
        for found in (dict(app_id=PUBLIC), dict(id="159"), dict(id=None)):
            data = self.listed()
            data["releases"][0].update(found)
            with self.subTest(found=found), self.assertRaisesRegex(SystemExit, "Check the published release"):
                self.publish(NONE, failed, data)
        with self.assertRaises(shorebird.CommandFailed) as stopped:
            self.publish(NONE, failed, NONE, failed, NONE, failed, NONE)
        self.assertIs(stopped.exception, failed)
        self.assertEqual((self.commands.count("release"), self.pauses), (3, [30, 60]))
        self.assertFalse(self.output.exists() or self.summary.exists())

    def test_one_lost_lookup_does_not_leave_a_platform_unregistered(self):
        path = self.windows_baseline()
        lost = shorebird.CommandFailed("::error::lookup", "fetch_failed")
        uploaded = dict(app_id=INTERNAL, platforms=["windows"], releases=self.listed()["releases"])
        self.publish(lost, lost, NONE, uploaded)
        self.assertEqual((self.commands, self.pauses), (["releases", "releases", "releases", "release"], [30, 60]))
        self.assert_registration("windows")
        self.output.unlink()
        self.summary.unlink()
        built = dict(app_id=INTERNAL, manifests=[dict(platform="windows", release_version="1.2.3+3", path=str(path))])
        with patch.object(shorebird, "configure"):
            self.publish(lost, NONE, built, operation=shorebird.build_release)
        self.assertEqual((self.commands, self.pauses), (["releases", "releases", "release"], [30]))
        # Never build or upload without knowing whether the version is taken.
        refused = shorebird.CommandFailed("::error::rights", "forbidden_role")
        for operation in (shorebird.build_release, shorebird.publish_release):
            for replies, pauses in (([lost] * 3, [30, 60]), ([refused], []), ([lost, self.listed()], [30])):
                with self.subTest(operation=operation, replies=replies), self.assertRaises(SystemExit):
                    self.publish(*replies, operation=operation)
                self.assertEqual((set(self.commands), self.pauses), ({"releases"}, pauses))
        self.assertFalse(self.output.exists() or self.summary.exists())

    def test_builds_uploads_and_lookups_have_their_own_limits(self):
        limits, run = {}, subprocess.run

        def record(command, **options):
            if command[0] == "shorebird":
                limits[" ".join(command[1:3])] = options["timeout"] // 60
            return run(command, **options)
        with patch.object(subprocess, "run", record):
            self.windows_baseline()
            shorebird.publish_release("windows")
            self.pubspec.write_text(self.pubspec.read_text().replace("    - shorebird.yaml\n", ""))
            (self.root / "shorebird.yaml").unlink()
            with patch.dict(os.environ, SHOREBIRD_MODE="patch"):
                shorebird.patch("windows", dry_run=False)
        self.assertEqual(limits, {"releases list": 15, "release windows": 120, "release --upload-from": 30,
                                  "patch windows": 120})

    def test_patch_handlers_skip_package_signing_and_artifacts(self):
        for platform in ("ios", "android"):
            workflow = steps(platform)
            gates = ["Check release payload"]
            if platform == "android":
                gates.append("Verify Android 16 KB ELF alignment")
            for gate in gates:
                self.assertLess(list(workflow).index(gate), list(workflow).index(REGISTER))
            for name, step in workflow.items():
                if ("signing" in name or "Apple certificate" in name or name.startswith("Rename ")
                        or step.get("uses", "").startswith("actions/upload-artifact") or "to Release" in name):
                    self.assertIn("env.PACKAGE_APP == 'true'", step["if"])
            self.assertEqual(workflow[REGISTER]["if"], "inputs.shorebird == 'release'")


class ShorebirdErrors(unittest.TestCase):
    def failure_of(self, outcome, *args, **options):
        """Run a command that ends in outcome and return the failure."""
        if not isinstance(outcome, Exception):
            outcome = [subprocess.CompletedProcess([], *outcome)]
        with patch.dict(os.environ, SHOREBIRD_TOKEN="fixture"), patch.object(subprocess, "run", side_effect=outcome):
            with self.assertRaises(shorebird.CommandFailed) as failure:
                shorebird.run_cli(*(args or ("patches", "info")), **options)
        self.assertTrue(str(failure.exception).startswith("::error::"))
        self.assertNotIn("sensitive", str(failure.exception))
        return failure.exception

    def test_known_codes_say_what_to_do_next(self):
        for code, advice in (("patch_approval_required", "Approve the request in the Shorebird console"),
                             ("patch_rollout_protected_channel", "its own request through Shorebird's API"),
                             ("patch_rollback_cache_error", "Start a new run with the same rollback"),
                             ("upgrade_required", "Update the version pinned in the workflows"),
                             ("forbidden_role", "lacks the rights"), ("release_locked", "Shorebird command failed.")):
            error = dict(code="process_exit", api_code=code, message="sensitive", hint="sensitive", details="sensitive")
            with self.subTest(code=code):
                failure = self.failure_of((70, json.dumps(dict(status="error", error=error)).encode()))
                self.assertEqual(failure.reason, code)
                self.assertIn(advice, str(failure))
                self.assertTrue(str(failure).endswith(f" ({code})"))

    def test_codes_are_printed_only_when_well_formed(self):
        unknown = ("::error::Shorebird command failed. Check the app, token, build, release and service status in "
                   "Shorebird before you try again.")
        for error, reason in ((dict(code="fetch_failed"), "fetch_failed"),
                              (dict(code="fetch_failed", api_code="x\n::error::sensitive"), "fetch_failed"),
                              (dict(code="Sensitive text"), None), (dict(code="a" * 65), None), (dict(code=7), None),
                              ({}, None), (None, None), ("sensitive", None)):
            with self.subTest(error=error):
                failure = self.failure_of((1, json.dumps(dict(status="error", error=error)).encode()))
                self.assertEqual(failure.reason, reason)
                self.assertEqual(str(failure), unknown + (f" ({reason})" if reason else ""))
        for result in ((1, b""), (1, b"sensitive"), (1, b"[]"), (0, b'{"status": "error"}'), (0, b'{"data": {}}'),
                       (0, b'{"status": "success", "data": []}'), (1, b'{"status": "success", "data": {}}')):
            with self.subTest(result=result):
                failure = self.failure_of(result)
                self.assertEqual((str(failure), failure.reason), (unknown, None))

    def test_refusals_without_a_code_are_recognized_from_the_advice(self):
        # Texts of the pinned CLI. It lists every kind of change in one refusal.
        publish = "sensitive. To publish the patch without them, pass "
        for message, hint, reason, advice in (
                ("sensitive", "To patch anyway, pass --allow-build-flag-diffs.", "build_flags_changed",
                 "Restore the BUILDER_CLIENT_DEFINES_JSON and SENTRY_DSN values"),
                ("sensitive", publish + "--allow-native-diffs.", "native_files_changed", "Native files differ"),
                ("sensitive", publish + "--allow-native-diffs --allow-asset-diffs.", "native_files_changed",
                 "compare the Xcode, NDK and SDK versions"),
                ("sensitive", publish + "--allow-asset-diffs.", "assets_changed", "Assets differ"),
                ("sensitive exceeds the configured assets.max_size_bytes limit of 0 B", None, "assets_changed",
                 "Ship them in a new release"),
                ("sensitive", "Not publishing. Lower --min-link-percentage to accept this patch", "link_percentage_low",
                 "Too little of the patched app")):
            with self.subTest(reason=reason, hint=hint):
                error = dict(code="process_exit", message=message, hint=hint)
                failure = self.failure_of((70, json.dumps(dict(status="error", error=error)).encode()))
                self.assertEqual(failure.reason, reason)
                self.assertIn(advice, str(failure))
                self.assertNotIn("--", str(failure))

    def test_lost_replies_say_what_to_check(self):
        # Shorebird may have made the change before the connection failed.
        expired = subprocess.TimeoutExpired("shorebird", 1800, output=b"sensitive")
        status = "the app, token, build, release and service status"
        for args, advice in ((("patch", "ios", "--no-pub"), "whether the patch was created"),
                             (("patch", "ios", "--no-pub", "--dry-run"), status),
                             (("release", "--upload-from", "manifest"), status),
                             (("patches", "info"), status), (("patches", "list"), status),
                             *((("patches", change), "whether the change was applied")
                               for change in ("promote", "rollout", "rollback"))):
            with self.subTest(args=args):
                failure = self.failure_of(expired, *args, timeout=1800)
                self.assertIn(f"within 30 minutes. Check {advice} in Shorebird before", str(failure))
                self.assertIsNone(failure.reason)
                failure = self.failure_of((1, b"sensitive"), *args)
                self.assertIn(f"command failed. Check {advice} in Shorebird before", str(failure))


if __name__ == "__main__":
    unittest.main()
