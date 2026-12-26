"""Release metadata and archive checks without access to a private repository."""

import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import yaml

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import release_input as release


class ReleaseChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        self.plan = dict(source="c" * 40, version="0.16.0", internal_build="0", android_build_type="both",
                         bundles={"linux-arm64": "a" * 64, "linux-x86_64": "b" * 64},
                         update={"version": "0.16.0", "minimum_server_version": "0.17.2"})

    def test_only_publish_validated_policy_and_paired_linux_builds(self):
        with patch.object(release, "Path", side_effect=lambda name: self.workspace / name):
            out = io.StringIO()
            release.publish_plan(self.plan, out)
            self.assertEqual(json.loads((self.workspace / "desktop-update.json").read_text()), self.plan["update"])
            linux = json.loads(dict(line.split("=", 1) for line in out.getvalue().splitlines())["linux"])
            self.assertEqual(linux, {"arm64": "c" * 40 + "-" + "a" * 64, "x86_64": "c" * 40 + "-" + "b" * 64})
        for change in [dict(source="main"), dict(version="1.2.3\nfoo=1"), dict(internal_build="dev"),
                       dict(update=None), dict(update=dict(self.plan["update"], version="1.2.3")),
                       dict(update=dict(self.plan["update"], extra="private")),
                       dict(bundles={"linux-arm64": "a" * 64}), dict(bundles={"other": "b" * 64}),
                       dict(bundles={"windows-x86_64": "a" * 64, "ios-arm64": "a" * 64})]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                release.check_plan({**self.plan, **change})

    def test_only_the_verified_plan_sets_release_versions(self):
        workflows = SCRIPTS.parent / "workflows"
        release_flow = yaml.safe_load((workflows / "release.yml").read_text())
        self.assertEqual(set(release_flow[True]["workflow_dispatch"]["inputs"]), {"manifest"})
        staging = (workflows / "auto_update.yaml").read_text()
        self.assertIn("ALLOW_DRAFT: ${{ inputs.testOnly }}", staging)
        self.assertNotIn("git push", staging)
        self.assertNotIn(".github/workflows/release.yml", staging)
        with patch.object(release.time, "time", return_value=1800000123):
            plan = dict(self.plan, bundles={"android-arm64": "e" * 64}, update=None)
            out = io.StringIO()
            release.publish_plan(plan, out)
            fields = dict(line.split("=", 1) for line in out.getvalue().splitlines())
        self.assertEqual(fields["version"], "0.16.0")
        self.assertEqual(fields["build_number"], "1800000123")

    def test_builder_checks_do_not_run_on_merge_or_branch_push(self):
        for path in (SCRIPTS.parent / "workflows").glob("test-*.yml"):
            with self.subTest(workflow=path.name):
                triggers = yaml.safe_load(path.read_text())[True]
                self.assertIn("pull_request", triggers)
                self.assertNotIn("push", triggers)

    def test_mobile_only_has_no_update_manifest(self):
        mobile = dict(self.plan, update=None, bundles={"android-arm64": "e" * 64})
        release.check_plan(mobile)
        with self.assertRaises(ValueError):
            release.check_plan(dict(mobile, update=self.plan["update"]))

    def test_no_private_access_or_source_workflows(self):
        workflows = SCRIPTS.parent / "workflows"
        jobs = yaml.safe_load((workflows / "release.yml").read_text())["jobs"]
        for path in [*workflows.glob("*.y*ml"), *SCRIPTS.parent.glob("actions/*/action.yml")]:
            with self.subTest(path=path):
                self.assertNotRegex(path.read_text().lower(), r"private_repo_token|admin_github_token|"
                                    r"appflowy-premium|rust-cache|cargo make|git-credentials|rust-toolchain")
        self.assertIn("github.run_attempt == 1", jobs["prepare"]["if"])
        self.assertIn("(github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/builder-v'))",
                      jobs["prepare"]["if"])
        activate = jobs["publish"]
        self.assertIn("needs.prepare.result == 'success'", activate["if"])
        for target in ("linux", "android", "ios", "macos", "windows"):
            self.assertIn("build-" + target, activate["needs"])
            self.assertIn(f"needs.build-{target}.result == 'success'", activate["if"])
        steps = jobs["prepare"]["steps"]
        self.assertEqual([s["uses"].split("@")[0] for s in steps if "uses" in s],
                         ["actions/checkout", "./.github/actions/release-input", "actions/upload-artifact"])
        self.assertEqual(steps[2]["with"]["path"], "desktop-update.json")
        self.assertIn("draft=true", steps[3]["run"])
        self.assertIn("desktop-update.json", steps[3]["run"])

    def test_reject_private_paths_and_foreign_libraries(self):
        for name in ("../Cargo.toml", "packages/example/Rust/main.rs", "lib/example.rs", "assets/.env",
                     "assets/Cargo.lock", "assets/private.zip", "packages/cargokit/build_pod.sh",
                     "assets/team.p12", "target/release/app", "windows/ffi.dll", "foo\\bar", "lib/.git/config",
                     "lib/test.pdb", "linux/.cargo/config", "libs/native.so.2", "linux/alternate.so"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                release.check_name("linux-x86_64", release.APP + name)
        for target, files in release.LIBRARIES.items():
            for name in files:
                release.check_name(target, release.APP + name)

    def test_archive_and_atomic_workspace(self):
        expected = dict(target="linux-x86_64", source="c" * 40, internal_build="1", version="0.16.0")
        def archive(extra=None, link=False):
            payload = io.BytesIO()
            elf = b"\x7fELF\x02\x01\x01" + bytes(9) + b"\x03\x00\x3e\x00" + bytes(44)
            project = {release.APP + name: b"x" for name in ("pubspec.yaml", "pubspec.lock", ".fvmrc", "lib/main.dart")}
            project.update({release.APP + name: elf for name in release.LINUX})
            project["builder.json"] = json.dumps(expected).encode()
            with tarfile.open(fileobj=payload, mode="w:gz") as tar:
                for name, data in [*project.items(), *(extra or [])]:
                    item = tarfile.TarInfo(name)
                    item.size = len(data)
                    if link and name == "builder.json":
                        item.type = tarfile.SYMTYPE
                    tar.addfile(item, io.BytesIO(data))
            payload.seek(0)
            return payload

        for data in (archive(link=True), archive([(release.APP + "lib/MAIN.dart", b"x")]),
                     archive([(release.APP + "foo.cmake", b"include(cargokit)")]),
                     archive([(release.APP + "lib/other.dart", b"-----BEGIN PRIVATE KEY-----")])):
            with self.assertRaises(ValueError):
                release.unpack(data, self.workspace, expected)
            self.assertFalse((self.workspace / "frontend").exists())
        with self.assertRaises(ValueError):
            release.unpack(archive(), self.workspace, dict(expected, internal_build="0"))
        release.unpack(archive(), self.workspace, expected)
        self.assertTrue((self.workspace / release.APP / "pubspec.yaml").is_file())
        self.assertFalse((self.workspace / "builder.json").exists())


if __name__ == "__main__":
    unittest.main()
