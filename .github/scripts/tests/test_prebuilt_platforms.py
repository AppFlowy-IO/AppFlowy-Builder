"""Test the public release platform boundaries with local, synthetic inputs."""

import base64
import json
import os
from pathlib import Path
import plistlib
import re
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


def platform_job(platform):
    workflow = yaml.safe_load((GITHUB / f"workflows/{platform}.yaml").read_text())
    return workflow["jobs"]["universal" if platform == "macos" else "build"]


def platform_steps(platform):
    return platform_job(platform)["steps"]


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
        self.assertRegex(steps["claim"]["env"]["BUILDER_BUNDLE_ORIGIN"], r"\Ahttps://[a-z0-9-]+\.[a-z0-9-]+\.ts\.net\Z")

        prepare = yaml.safe_load((GITHUB / "workflows/release.yml").read_text())["jobs"]["prepare"]
        callers = {"manifest": prepare["steps"][1], **{p: platform_steps(p)[1] for p in PLATFORMS}}
        for name, step in callers.items():
            with self.subTest(caller=name):
                self.assertEqual(step["uses"], "./.github/actions/release-input")
                for field in ("ts_client_id", "ts_audience"):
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


def evaluate(text, **context):
    """Fill in the GitHub expressions of a setting. Like Python, && and || return an operand."""
    def value(match):
        source = re.sub(r"'[^']*'|(?:\w+\.)+(\w+)", lambda name: name[1] or name[0], match[1])
        result = eval(source.replace("&&", " and ").replace("||", " or ").strip(), {}, context)
        return str(result).lower() if isinstance(result, bool) else result
    return re.sub(r"\$\{\{(.+?)\}\}", value, text)


def applies(step, **context):
    return "if" not in step or evaluate("${{ " + step["if"] + " }}", **context) == "true"


class ShorebirdWorkflows(unittest.TestCase):
    KEY = "secrets.SHOREBIRD_TOKEN"
    MODES = ("", "release", "dry-run", "patch")

    def key_jobs(self):
        """Return the jobs that use the Shorebird key. Every other job must stay out of its environment."""
        jobs = []
        for platform in PLATFORMS:
            workflow = yaml.safe_load((GITHUB / f"workflows/{platform}.yaml").read_text())
            for name, job in workflow["jobs"].items():
                if self.KEY in str(job):
                    jobs.append((platform, name, job))
                else:
                    self.assertNotIn("environment", job, name)
        self.assertEqual([(platform, name) for platform, name, _ in jobs], [
            ("linux", "build"), ("linux", "register-linux"), ("macos", "universal"),
            ("windows", "build"), ("android", "build"), ("ios", "build")])
        return jobs

    def test_settings_that_select_the_release_are_passed_unchanged(self):
        expected = {
            "SHOREBIRD_REGISTRATION": "${{ inputs.registration }}",
            "SHOREBIRD_MODE": "${{ inputs.shorebird }}",
            "SHOREBIRD_APP_ID": "${{ vars.SHOREBIRD_APP_ID }}",
            "SHOREBIRD_INTERNAL_APP_ID": "${{ vars.SHOREBIRD_INTERNAL_APP_ID }}",
            "INTERNAL_BUILD": "${{ inputs.internal_build }}",
            "BUILD_VERSION": "${{ inputs.build_name }}",
            "BUILD_NUMBER": "${{ inputs.build_number }}",
            # A release first reads this after every platform is ready.
            "RELEASE_BUNDLE": "${{ inputs.bundle }}",
        }
        for platform, name, job in self.key_jobs():
            settings = dict(expected)
            if (platform, name) == ("linux", "build"):
                settings["RELEASE_BUNDLE"] = "${{ fromJSON(inputs.bundle)[matrix.arch] }}"
                settings["SHOREBIRD_MODE"] = "${{ matrix.arch == 'x86_64' && inputs.shorebird || '' }}"
            elif name == "register-linux":
                del settings["SHOREBIRD_REGISTRATION"]
                settings["RELEASE_BUNDLE"] = "${{ fromJSON(inputs.bundle).x86_64 }}"
            for setting, value in settings.items():
                with self.subTest(platform=platform, job=name, setting=setting):
                    self.assertEqual(job["env"][setting], value)
                    self.assertFalse([step for step in job["steps"] if setting in step.get("env", {})])
        callers = yaml.safe_load((GITHUB / "workflows/release.yml").read_text())["jobs"]
        for prefix in ("build-", "patch-"):
            for platform in PLATFORMS:
                for setting in ("internal_build", "registration", "shorebird", "targets"):
                    with self.subTest(caller=prefix + platform, setting=setting):
                        self.assertEqual(callers[prefix + platform]["with"][setting],
                                         "${{ needs.prepare.outputs." + setting + " }}")

    def test_every_workflow_installs_the_same_shorebird_cli(self):
        installs = {}
        for path in (GITHUB / "workflows").glob("*.y*ml"):
            for job in yaml.safe_load(path.read_text())["jobs"].values():
                for step in job.get("steps", ()):
                    if "setup-shorebird" in step.get("uses", ""):
                        installs.setdefault(path.name, []).append(step)
        for name, steps in installs.items():
            for step in steps:
                with self.subTest(workflow=name):
                    self.assertEqual(step["with"]["shorebird-version"], "1.6.162")
                    self.assertFalse(step["with"]["cache"])
                    if name != "shorebird_manage.yml":
                        self.assertEqual(step["with"]["flutter-version"], "${{ env.FLUTTER_VERSION }}")
        self.assertEqual(installs.keys(), {f"{platform}.yaml" for platform in PLATFORMS} | {"shorebird_manage.yml"})

    def test_only_shorebird_builds_enter_the_environment_with_the_key(self):
        for platform, name, job in self.key_jobs():
            register = name == "register-linux"
            self.assertEqual(job["timeout-minutes"], 200 if register else 240)
            for mode in self.MODES:
                for arch in ("x86_64", "arm64") if platform == "linux" else ("",):
                    with self.subTest(platform=platform, job=name, mode=mode, arch=arch):
                        selected = register or (mode != "" and arch != "arm64")
                        self.assertEqual(evaluate(job["environment"], shorebird=mode, arch=arch),
                                         "shorebird-release" if selected else "")

    def test_ordinary_builds_never_pass_the_key_to_a_step(self):
        received = {mode: set() for mode in self.MODES}
        for platform, name, job in self.key_jobs():
            self.assertNotIn(self.KEY, str(job["env"]))
            if name == "register-linux":
                self.assertEqual(job["if"], "inputs.shorebird == 'release'")
                continue
            for mode in self.MODES:
                context = dict(shorebird=mode, arch="x86_64", SHOREBIRD_TOKEN="key")
                for setting in ("SHOREBIRD_MODE", "PACKAGE_APP"):
                    context[setting] = evaluate(job["env"][setting], **context)
                received[mode].update((platform, step["name"]) for step in job["steps"] if self.KEY in str(step)
                                      and applies(step, **context)
                                      and evaluate(step["env"]["SHOREBIRD_TOKEN"], **context))
        mobile = {(platform, "Check or stage a Shorebird patch") for platform in ("android", "ios")}
        desktop = {(platform, "Build with Shorebird") for platform in ("macos", "windows", "linux")}
        self.assertEqual(received[""], set())
        self.assertEqual(received["dry-run"], mobile | desktop)
        self.assertEqual(received["patch"], mobile | desktop)
        self.assertEqual(received["release"], desktop | {
            ("android", "Build AppFlowy"), ("ios", "Build and export signed IPA"),
            ("linux", "Seal Linux registration inputs"),
            *((platform, "Publish the verified Shorebird baseline")
              for platform in ("android", "ios", "macos", "windows"))})

    def test_pull_requests_run_the_windows_launcher_test_on_windows(self):
        jobs = yaml.safe_load((GITHUB / "workflows/test-release-inputs.yml").read_text())["jobs"]
        name = "test_shorebird_windows_release.py"
        self.assertTrue((GITHUB / "scripts/tests" / name).is_file())
        self.assertEqual(jobs["windows-launcher"]["runs-on"], "windows-latest")
        self.assertIn(f"-p '{name}'", jobs["windows-launcher"]["steps"][-1]["run"])

    def test_every_action_is_pinned_to_one_commit(self):
        # These files run in a job that gets a Shorebird key.
        files = [*(f"workflows/{platform}.yaml" for platform in PLATFORMS), "workflows/shorebird_manage.yml",
                 *(path.relative_to(GITHUB) for path in GITHUB.glob("actions/*/action.y*ml"))]
        self.assertGreater(len(files), 7)
        commits = {}
        for name in files:
            for action in re.findall(r"(?m)^ +(?:- )?uses: (?!\./)(.+)$", (GITHUB / name).read_text()):
                with self.subTest(file=str(name), action=action):
                    self.assertRegex(action, r"^[\w-]+/[\w-]+@[0-9a-f]{40} # v[0-9.]+$")
                    commits.setdefault(action.partition("@")[0], set()).add(action)
        self.assertGreater(len(commits), 5)
        self.assertEqual({len(pins) for pins in commits.values()}, {1}, commits)

    def sign(self, codesign):
        """Run the real signing step with stand-ins for Apple's tools."""
        step = script("macos", "Codesign AppFlowy").replace("/usr/bin/codesign", "codesign")
        memory = "com.apple.security.cs.allow-unsigned-executable-memory"
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            for name, source in (("security", "exit 0"), ("codesign", codesign),
                                 ("python", f'exec {sys.executable} "$@"')):
                (temp / name).write_text("#!/bin/bash\n" + source + "\n")
                (temp / name).chmod(0o755)
            for name, rights in (("nested.entitlements", {}), ("Release.entitlements", {memory: True})):
                (temp / name).write_bytes(plistlib.dumps(rights))
            for arch in ("universal", "arm64", "x86_64"):
                (temp / arch / "AppFlowy.app").mkdir(parents=True)
            env = dict(PATH=f"{temp}:{os.environ['PATH']}", SHOREBIRD_MODE="release", RUNNER_TEMP=str(temp),
                       CERTIFICATE="eA==", PASSWORD="fixture", CODESIGN_ID="id", MACOS_APP_RELEASE_PATH=str(temp),
                       MACOS_ENTITLEMENTS_PATH=str(temp / "Release.entitlements"), CALLS=str(temp / "calls"))
            result = subprocess.run(["bash", "-e", "-c", step], env=env, capture_output=True, text=True)
            calls = (temp / "calls").read_text().replace(str(temp) + "/", "").splitlines()
        return result, calls

    def test_only_the_main_macos_app_may_run_memory_that_patches_need(self):
        # Keep the entitlements of the last signature, as a signed app does.
        real = """app="${@: -1}"; [[ "$app" != -v ]] || app="${@: -2:1}"
        while (( $# )); do case "$1" in
          --deep) deep=1 ;;  --verify) exit 0 ;;  -d) cat "$app/signed"; exit ;;  --entitlements) rights="$2" ;;
        esac; shift; done
        echo "$app ${deep:+nested }${rights##*/}" >> "$CALLS"; cp "$rights" "$app/signed"
        """
        result, calls = self.sign(real)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [line for arch in ("universal", "arm64", "x86_64") for line in (
            f"{arch}/AppFlowy.app nested nested.entitlements", f"{arch}/AppFlowy.app Release.entitlements")])
        # Like an app that kept the entitlements of its first signature.
        result, calls = self.sign(real.replace('cp "$rights"', '[[ -z "${deep:-}" ]] || cp "$rights"'))
        self.assertEqual((result.returncode, len(calls)), (1, 2))
        self.assertIn("::error::The signed app lacks the entitlement", result.stdout)

    def test_releases_and_patches_use_one_xcode(self):
        for platform, runner, xcode in (("ios", "macos-26-intel", "latest-stable"), ("macos", "macos-latest", None)):
            job = platform_job(platform)
            select, = [step for step in job["steps"] if step.get("uses", "").startswith("maxim-lobanov/setup-xcode@")]
            install = next(step for step in job["steps"] if "setup-shorebird" in step.get("uses", ""))
            self.assertLess(job["steps"].index(select), job["steps"].index(install))
            for mode in self.MODES:
                with self.subTest(platform=platform, mode=mode):
                    self.assertEqual(evaluate(job["runs-on"], shorebird=mode), "macos-26" if mode else runner)
                    chosen = (evaluate(select["with"]["xcode-version"], shorebird=mode)
                              if applies(select, SHOREBIRD_MODE=mode) else None)
                    self.assertEqual(chosen, "26.6" if mode else xcode)

    def test_android_keeps_the_built_files_for_the_later_registration(self):
        steps = platform_steps("android")
        for name, folder, built in (("Rename APK", "flutter-apk", "app-release.apk"),
                                    ("Rename AAB", "bundle/release", "app-release.aab")):
            step, = [step for step in steps if step.get("name") == name]
            self.assertEqual(step["working-directory"], "frontend/appflowy_flutter/build/app/outputs/" + folder)
            with self.subTest(step=name), tempfile.TemporaryDirectory() as temp:
                (Path(temp) / built).write_bytes(b"built")
                subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], cwd=temp, check=True,
                               env={**os.environ, "BUILD_VERSION": "1.2.3"})
                files = {path.name: path.read_bytes() for path in Path(temp).iterdir()}
                self.assertEqual(len(files), 2)
                self.assertEqual(set(files.values()), {b"built"})
                self.assertIn(built, files)

    def test_desktop_packages_are_made_from_a_copy_of_the_built_app(self):
        # The registration uploads the original build after the packaging.
        with tempfile.TemporaryDirectory() as temp:
            built = Path(temp) / "app/build/macos/Build/Products/Release/AppFlowy.app/Contents/Info.plist"
            built.parent.mkdir(parents=True)
            built.write_bytes(b"built")
            subprocess.run(["bash", "-eo", "pipefail", "-c", script("macos", "Stage desktop application")],
                           cwd=Path(temp) / "app", check=True,
                           env={**os.environ, "GITHUB_WORKSPACE": temp, "MACOS_APP_RELEASE_PATH": "product/macos"})
            packaged = Path(temp) / "product/macos/AppFlowy.app/Contents/Info.plist"
            self.assertEqual((built.read_bytes(), packaged.read_bytes()), (b"built", b"built"))
        windows = script("windows", "Stage desktop application")
        self.assertIn('Copy-Item -Recurse $source "$output\\AppFlowy"', windows)
        self.assertNotIn("Move-Item", windows)


class PublishRelease(unittest.TestCase):
    def setUp(self):
        self.jobs = yaml.safe_load((GITHUB / "workflows/release.yml").read_text())["jobs"]
        self.steps = {step["name"]: step for step in self.jobs["publish"]["steps"] if "name" in step}

    def test_every_job_gets_the_same_list_of_selected_platforms(self):
        targets = self.jobs["prepare"]["outputs"]["targets"]
        for selected in (["android"], ["ios", "linux"], ["macos", "windows"], list(PLATFORMS)):
            outputs = {platform: "bundle" if platform in selected else "" for platform in PLATFORMS}
            self.assertCountEqual(evaluate(targets, **outputs).split(), selected)
        validate = self.steps["Validate every selected platform registration"]
        self.assertEqual(validate["env"]["TARGETS"], "${{ needs.prepare.outputs.targets }}")

    def test_only_publication_can_be_repeated(self):
        self.assertIn("github.run_attempt == 1", self.jobs["prepare"]["if"])
        self.assertNotIn("run_attempt", self.jobs["publish"]["if"])
        for platform in PLATFORMS:
            self.assertIn(f"(needs.prepare.outputs.{platform} == '' || needs.build-{platform}.result == 'success')",
                          self.jobs["publish"]["if"])
        self.assertNotIn("SHOREBIRD_TOKEN", str(self.jobs["publish"]))
        save = self.steps["Save the identities before making the release public"]
        self.assertEqual(save["with"], {"name": "shorebird-registration", "path": "registration.json",
                                        "if-no-files-found": "error", "overwrite": True, "retention-days": 90})
        self.assertEqual(list(self.steps), [
            "Validate every selected platform registration", "Save the identities before making the release public",
            "Publish after all selected jobs succeed"])

    @unittest.skipIf(sys.platform == "win32", "These steps run on Linux")
    def test_a_shorebird_draft_warns_against_publishing_it_by_hand(self):
        create, = [step for step in self.jobs["prepare"]["steps"] if step.get("id") == "release"]
        publish = self.steps["Publish after all selected jobs succeed"]
        for step in (create, publish):
            self.assertRegex(step["env"]["SHOREBIRD"], r"^\$\{\{ (needs\.prepare|steps\.plan)\.outputs\.shorebird \}\}$")
        ordinary = "Release 1.2.3 built from abc with Builder def."
        for mode in ("", "release"):
            calls = []
            for step in (create, publish):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    (root / "gh").write_text('#!/bin/bash\nprintf "%s\\0" "$@" > "$CALLS"\n')
                    (root / "gh").chmod(0o755)
                    env = dict(PATH=f"{root}:{os.environ['PATH']}", CALLS=str(root / "calls"), VERSION="1.2.3",
                               SOURCE="abc", SHOREBIRD=mode, TAG="tag", GITHUB_RUN_ID="42", GITHUB_REPOSITORY="o/r",
                               GITHUB_SHA="def", GITHUB_OUTPUT=str(root / "output"))
                    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root, env=env, check=True)
                    calls.append((root / "calls").read_text().split("\0")[:-1])
            # A release from an older tag would fail after hours of builds.
            self.assertNotIn("target_commitish", str(calls))
            (body,), arguments = [part for part in calls[0] if part.startswith("body=")], calls[1]
            self.assertEqual(arguments[:6], ["release", "edit", "tag", "--repo", "o/r", "--draft=false"])
            with self.subTest(mode=mode):
                if mode:
                    self.assertRegex(body, "^body=.*Do not publish this draft by hand.*Run 42 publishes it")
                    self.assertEqual(arguments[6:], ["--notes", ordinary])
                else:
                    self.assertEqual(body, "body=" + ordinary)
                    self.assertEqual(arguments[6:], [])

    def test_ios_build_number_depends_on_the_audience(self):
        for prefix in ("build-", "patch-"):
            number = self.jobs[prefix + "ios"]["with"]["build_number"]
            self.assertEqual([evaluate(number, internal_build=audience) for audience in ("1", "0")], ["1", "2"])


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
