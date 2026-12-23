"""Test the public release platform boundaries with local, synthetic inputs."""

import base64
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile

import yaml


GITHUB = Path(__file__).resolve().parents[2]
PLATFORMS = {
    "linux": "linux-${{ matrix.arch }}",
    "macos": "macos-universal",
    "windows": "windows-x86_64",
    "android": "android-arm64",
    "ios": "ios-arm64",
}


def platform_steps(platform):
    workflow = yaml.safe_load((GITHUB / f"workflows/{platform}.yaml").read_text())
    return workflow["jobs"]["universal" if platform == "macos" else "build"]["steps"]


def script(platform, name):
    return next(step["run"] for step in platform_steps(platform) if step.get("name") == name)


class PlatformWorkflows(unittest.TestCase):
    def test_release_variables_are_resolved_by_each_workflow(self):
        source = (GITHUB / "actions/release-input/action.yml").read_text()
        self.assertNotRegex(source, r"\bvars\s*[.\[]")
        action = yaml.safe_load(source)
        steps = {s["id"]: s for s in action["runs"]["steps"] if "id" in s}
        self.assertEqual(steps["connect"]["with"]["oauth-client-id"], "${{ inputs.ts_client_id }}")
        self.assertEqual(steps["connect"]["with"]["audience"], "${{ inputs.ts_audience }}")
        self.assertEqual(steps["claim"]["env"]["BUILDER_BUNDLE_ORIGIN"], "${{ inputs.bundle_origin }}")

        prepare = yaml.safe_load((GITHUB / "workflows/release.yml").read_text())["jobs"]["prepare"]
        callers = {"manifest": prepare["steps"][1], **{p: platform_steps(p)[1] for p in PLATFORMS}}
        for name, step in callers.items():
            with self.subTest(caller=name):
                self.assertEqual(step["uses"], "./.github/actions/release-input")
                for field in ("ts_client_id", "ts_audience", "bundle_origin"):
                    self.assertTrue(action["inputs"][field]["required"])
                    self.assertEqual(step["with"][field], "${{ vars.BUILDER_" + field.upper() + " }}")

    def test_pull_request_loads_action_without_private_access(self):
        workflow = yaml.safe_load((GITHUB / "workflows/test-release-inputs.yml").read_text())
        self.assertEqual(set(workflow[True]), {"pull_request"})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        smoke, = [s for s in workflow["jobs"]["contracts"]["steps"]
                  if s.get("uses") == "./.github/actions/release-input"]
        self.assertNotIn("${{", str(smoke))
        action = yaml.safe_load((GITHUB / "actions/release-input/action.yml").read_text())
        required = {k for k, v in action["inputs"].items() if v["required"]}
        self.assertEqual(set(smoke["with"]), required)
        _, connect, claim, disconnect = action["runs"]["steps"]
        self.assertEqual(connect["if"], "github.event_name == 'workflow_dispatch'")
        self.assertEqual(claim["if"], "steps.connect.outcome == 'success'")
        self.assertEqual(disconnect["if"], "always() && steps.connect.outcome == 'success'")

    def test_only_builder_is_checked_out_and_release_input_is_verified_first(self):
        for platform, target in PLATFORMS.items():
            with self.subTest(platform=platform):
                source = (GITHUB / f"workflows/{platform}.yaml").read_text()
                self.assertNotRegex(source.lower(), r"workflow_dispatch|cargo|rust-cache|rustup|rust-toolchain|"
                                    r"private_repo_token|admin_github_token|appflowy-premium|actions/cache@")
                steps = platform_steps(platform)
                checkouts = [s for s in steps if s.get("uses", "").startswith("actions/checkout@")]
                self.assertEqual(checkouts, [steps[0]])
                self.assertEqual(checkouts[0]["with"], {"persist-credentials": False})
                self.assertEqual(steps[1]["uses"], "./.github/actions/release-input")
                self.assertNotIn("secrets.", str(steps[:2]))
                self.assertEqual(steps[1]["with"]["target"], target)
                self.assertEqual(steps[1]["with"]["bundle"], "${{ fromJSON(inputs.bundle)[matrix.arch] }}"
                                 if platform == "linux" else "${{ inputs.bundle }}")
                self.assertEqual(steps[2]["uses"], "./.github/actions/configure-release")
                self.assertEqual(steps[2]["with"]["target"], platform)
                self.assertEqual(sum("--dart-define-from-file=" in step.get("run", "") for step in steps), 1)
                self.assertFalse(any(s.get("with", {}).get("cache") for s in steps))
                for step in steps:
                    if step.get("uses", "").startswith("actions/upload-artifact@"):
                        self.assertNotRegex(step["with"]["path"], r"debug|\.xcarchive|\.dart$|\.so$|\.a$|\.dll$")

    def test_platform_and_caller_inputs_are_consistent(self):
        parent = yaml.safe_load((GITHUB / "workflows/release.yml").read_text())["jobs"]
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                caller = parent[f"build-{platform}"]
                workflow = yaml.safe_load((GITHUB / f"workflows/{platform}.yaml").read_text())
                # PyYAML 1.1 interprets unquoted on as a boolean.
                contract = workflow.get(True, workflow.get("on"))["workflow_call"]
                self.assertEqual(set(caller["secrets"]), set(contract["secrets"]))
                self.assertEqual(set(caller["with"]), set(contract["inputs"]))
                self.assertEqual(caller["uses"], f"./.github/workflows/{platform}.yaml")

    def test_ios_release_uploads_only_the_staged_ipa_and_archive_zip(self):
        upload, = [step for step in platform_steps("ios") if step.get("name") == "Upload IPA"]
        self.assertEqual(upload["with"]["if-no-files-found"], "error")
        self.assertEqual(upload["with"]["path"],
                         "frontend/appflowy_flutter/build/ios/distribution/AppFlowy-${{ inputs.build_name }}.ipa")
        release = script("ios", "Upload IPA and Xcode archive to Release")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staged = root / "frontend/appflowy_flutter/build/ios/distribution"
            staged.mkdir(parents=True)
            filenames = ["AppFlowy-1.2.3.ipa", "AppFlowy-1.2.3.xcarchive.zip"]
            for name in [*filenames, "signing.log"]:
                (staged / name).touch()
            curl = root / "curl"
            curl.write_text("""#!/bin/bash
set -eu
while [[ "$1" != "--data-binary" ]]; do shift; done
[[ "$2" == @frontend/appflowy_flutter/build/ios/distribution/* && -f "${2#@}" ]]
[[ "$3" == "https://example.invalid/uploads?name=${2##*/}" ]]
echo "${2##*/}"
""")
            curl.chmod(0o755)
            env = dict(PATH=f"{root}:{os.environ['PATH']}", BUILD_VERSION="1.2.3",
                       UPLOAD_URL="https://example.invalid/uploads{?name,label}", GH_TOKEN="fixture")
            result = subprocess.run(["bash", "-c", release], cwd=root, env=env,
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.splitlines(), filenames)

    def test_android_checks_every_requested_format_and_native_library(self):
        verify = script("android", "Verify Android 16 KB ELF alignment")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "build/app/outputs"
            apk = root / "flutter-apk/app-release.apk"
            aab = root / "bundle/release/app-release.aab"
            names = ("libdart_ffi.so", "libsuper_native_extensions.so",
                     "libirondash_engine_context_native.so", "libc++_shared.so")

            def write(path, libraries, alignment=16384):
                prefix = "base/" if path == aab else ""
                path.parent.mkdir(parents=True, exist_ok=True)
                image = bytearray(120)
                image[:6] = b"\x7fELF\x02\x01"
                struct.pack_into("<Q", image, 32, 64)
                struct.pack_into("<HH", image, 54, 56, 1)
                struct.pack_into("<I", image, 64, 1)  # PT_LOAD
                struct.pack_into("<Q", image, 112, alignment)
                with zipfile.ZipFile(path, "w") as archive:
                    for name in libraries:
                        archive.writestr(f"{prefix}lib/arm64-v8a/{name}", image)

            def check(kind):
                return subprocess.run(["bash", "-eo", "pipefail", "-c", verify], cwd=temp,
                                      env={**os.environ, "BUILD_TYPE": kind}, capture_output=True)
            write(apk, names)
            self.assertEqual(check("apk").returncode, 0)
            self.assertNotEqual(check("both").returncode, 0)
            write(aab, names[:-1])
            self.assertNotEqual(check("appbundle").returncode, 0)
            write(aab, names)
            self.assertEqual(check("both").returncode, 0)
            write(apk, names, alignment=4096)
            self.assertNotEqual(check("both").returncode, 0)


class ReleasePayload(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def verify(self, *args):
        return subprocess.run([sys.executable, "-I", "-B", str(GITHUB / "scripts/verify_release_payload.py"), *args],
                              text=True, capture_output=True)

    def test_directory_preserves_realistic_assets_but_rejects_private_outputs(self):
        for asset in ("lib/libdart_ffi.so", "assets/target/rust.svg", "AppFlowy.exe"):
            file = self.root / asset
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()
        self.assertEqual(self.verify("--directory", self.root).returncode, 0)
        for name in ("sample.rs", "src.RS", "Cargo.toml", "Cargo.lock", "native.a", "trace.pdb", "plugin.rlib"):
            with self.subTest(name=name):
                path = self.root / name
                path.touch()
                self.assertNotEqual(self.verify("--directory", self.root).returncode, 0)
                path.unlink()

    @unittest.skipIf(sys.platform == "win32", "Framework layout uses Unix symlinks")
    def test_framework_links_must_remain_internal(self):
        version = self.root / "Versions/A"
        version.mkdir(parents=True)
        (version / "Framework").touch()
        (version.parent / "Current").symlink_to("A")
        self.assertEqual(self.verify("--directory", self.root).returncode, 0)
        (self.root / "outside").symlink_to("..")
        self.assertNotEqual(self.verify("--directory", self.root).returncode, 0)

    def test_mobile_archives_reject_source_and_debug_files_without_printing_names(self):
        paths = []
        for suffix in ("apk", "ipa", "aab"):
            file = self.root / f"release.{suffix}"
            with zipfile.ZipFile(file, "w") as archive:
                archive.writestr("lib/arm64-v8a/libdart_ffi.so", b"fixture")
            paths.append(file)
        self.assertEqual(self.verify("--archive", *paths).returncode, 0)
        for path, bad in zip(paths, ("src/lib.rs", "Framework.dSYM/native", r"cargo\Cargo.lock")):
            with self.subTest(path=path):
                copy = self.root / f"invalid{path.suffix}"
                with zipfile.ZipFile(copy, "w") as archive:
                    archive.writestr("private-input/" + bad, b"fixture")
                result = self.verify("--archive", path, copy)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("private-input", result.stdout + result.stderr)

    def test_gate_runs_before_packaging_and_uploads(self):
        for platform, before in {"macos": "Prepare architecture-specific apps", "windows": "Archive Asset",
                                 "linux": "Archive Asset", "android": "Upload APK", "ios": "Upload IPA"}.items():
            with self.subTest(platform=platform):
                steps = platform_steps(platform)
                names = [s["name"] for s in steps if "name" in s]
                self.assertLess(names.index("Check release payload"), names.index(before))
                self.assertIn("verify_release_payload.py", script(platform, "Check release payload"))


class ClientSettings(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="builder input ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = self.root / "frontend/appflowy_flutter"
        for directory in ("lib", "android/app", "ios/Runner"):
            (self.app / directory).mkdir(parents=True)
        (self.app / ".fvmrc").write_text('{"flutter":"3.44.9"}')
        self.settings = {
            "RUNNER_TEMP": temp.name,
            "GITHUB_ENV": str(self.root / "env"),
            "INTERNAL_BUILD": "1",
            "CLIENT_DEFINES": json.dumps({key: "sample" for key in (
                "UNSPLASH_ACCESS_KEY_A", "UNSPLASH_ACCESS_KEY_B", "UNSPLASH_SECRET_KEY_A",
                "UNSPLASH_SECRET_KEY_B", "DRIVE_PICKER_APP_ID", "DRIVE_PICKER_DEVELOPER_KEY",
            )}),
            "FIREBASE_OPTIONS": base64.b64encode(b"client fixture").decode(),
            "GOOGLE_SERVICES": base64.b64encode(b"google fixture").decode(),
            "SENTRY_DSN": "",
        }

    def configure(self, target):
        action = yaml.safe_load((GITHUB / "actions/configure-release/action.yml").read_text())
        return subprocess.run(["bash", "-eo", "pipefail", "-c", action["runs"]["steps"][0]["run"]],
                              cwd=self.root, env={**os.environ, **self.settings, "RELEASE_TARGET": target},
                              capture_output=True, text=True)

    def test_android_client_settings_never_become_environment_outputs(self):
        settings = json.loads(self.settings["CLIENT_DEFINES"])
        settings["DRIVE_PICKER_DEVELOPER_KEY"] = ""
        self.settings["CLIENT_DEFINES"] = json.dumps(settings)
        result = self.configure("android")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual((self.root / "env").read_text(), "FLUTTER_VERSION=3.44.9\n")
        self.assertEqual((self.app / "lib/firebase_options.dart").read_bytes(), b"client fixture")
        self.assertEqual((self.app / "android/app/google-services.json").read_bytes(), b"google fixture")
        self.assertFalse((self.app / "ios/Runner/GoogleService-Info.plist").exists())
        self.assertEqual(json.loads((self.root / "client-defines.json").read_text())["INTERNAL_BUILD"], "1")

    def test_refuse_unknown_or_missing_client_defines(self):
        self.settings["CLIENT_DEFINES"] = '{"UNRELATED":"sample"}'
        self.assertNotEqual(self.configure("ios").returncode, 0)
        self.assertFalse((self.root / "client-defines.json").exists())

    def test_verified_project_cannot_supply_its_own_client_settings(self):
        output = self.app / "lib/firebase_options.dart"
        output.write_bytes(b"existing")
        self.assertNotEqual(self.configure("windows").returncode, 0)
        self.assertEqual(output.read_bytes(), b"existing")


if __name__ == "__main__":
    unittest.main()
