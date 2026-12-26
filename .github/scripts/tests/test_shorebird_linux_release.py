"""Exercise the Linux-only registration handoff without a Flutter SDK or network."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/linux.yaml").read_text())
JOBS = WORKFLOW["jobs"]
BUILD = {s["name"]: s for s in JOBS["build"]["steps"]}
REGISTER = JOBS["register-linux"]
SEAL = BUILD["Seal Linux registration inputs"]
RESTORE = next(s for s in REGISTER["steps"] if "shorebird_linux.py restore" in s.get("run", ""))
MANIFEST = Path("build/shorebird/release-linux.json")
SUPPLEMENT = Path("build/linux/shorebird")
BUNDLE = Path("build/linux/x64/release/bundle")


class LinuxRegistration(unittest.TestCase):
    def test_register_only_after_both_architectures_pass_and_packages_reach_draft(self):
        self.assertNotIn("Publish the verified Shorebird baseline", BUILD)
        self.assertEqual(REGISTER["if"], "inputs.shorebird == 'release'")
        self.assertCountEqual(REGISTER["needs"], ["build", "archive-smoke-test", "deb-install-test", "publish-linux"])
        for job in ("archive-smoke-test", "deb-install-test"):
            self.assertCountEqual(JOBS[job]["strategy"]["matrix"]["arch"], ["x86_64", "arm64"])
        self.assertIn("x86_64", REGISTER["env"]["RELEASE_BUNDLE"])
        self.assertEqual(REGISTER["steps"][-1]["id"], "register")
        # Restore selects the release's own SDK. Waiting needs this run's jobs.
        self.assertEqual([step["name"] for step in REGISTER["steps"][-4:]], [
            RESTORE["name"], "Install Shorebird and its pinned Flutter SDK",
            "Wait for every selected platform", "Publish the verified Shorebird baseline"])
        self.assertEqual(REGISTER["permissions"], {"contents": "read", "actions": "read"})
        self.assertEqual(JOBS["build"]["permissions"], {"contents": "read", "id-token": "write"})
        self.assertEqual(REGISTER["outputs"]["registration"], "${{ steps.register.outputs.registration }}")
        self.assertEqual(WORKFLOW[True]["workflow_call"]["outputs"]["registration"]["value"],
                         "${{ jobs.register-linux.outputs.registration }}")
        upload = BUILD["Transfer sealed Linux registration inputs"]
        self.assertEqual(upload["if"], "env.SHOREBIRD_MODE == 'release'")
        self.assertEqual(upload["with"]["path"], "${{ runner.temp }}/linux-registration.fernet")
        self.assertEqual(upload["with"]["retention-days"], 1)
        downloads = [step["with"]["name"] for step in REGISTER["steps"]
                     if "download-artifact" in step.get("uses", "")]
        self.assertCountEqual(downloads, [upload["with"]["name"], "AppFlowy-${{ inputs.build_name }}-linux.tar.gz"])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="Linux handoff "))).resolve()
        self.app = self.root / "source"
        self.out = self.root / "linux-registration"
        self.sealed = self.root / "linux-registration.fernet"
        self.tarball = self.root / "AppFlowy-1.2.3-linux.tar.gz"
        self.env = dict(GITHUB_REPOSITORY="org/Builder", GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1",
                        RELEASE_BUNDLE="a" * 40 + "-" + "b" * 64, BUILD_VERSION="1.2.3", BUILD_NUMBER="4",
                        INTERNAL_BUILD="1", SHOREBIRD_TOKEN="fixture", FLUTTER_VERSION="3.44.9",
                        RUNNER_TEMP=str(self.root), LINUX_TARBALL=str(self.tarball),
                        GITHUB_WORKSPACE=str(ROOT), GITHUB_ENV=str(self.root / "env"),
                        PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
        manifest = dict(root="../..", release_type="linux", flutter_version="3.44.9", symbols=[],
                        artifacts=[dict(path=BUNDLE.as_posix())], supplement=dict(path=SUPPLEMENT.as_posix()))
        (self.app / MANIFEST).parent.mkdir(parents=True)
        (self.app / MANIFEST).write_text(json.dumps(manifest))
        (self.app / SUPPLEMENT).mkdir(parents=True)
        (self.app / SUPPLEMENT / "build_flags.json").write_text("sensitive build metadata")
        for private in ("lib/main.dart", "build/shorebird/symbols/app.symbols", "client-defines.json"):
            path = self.app / private
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("private build inputs")
        (self.app / BUNDLE).mkdir(parents=True)
        app = self.app / BUNDLE / "AppFlowy"
        app.write_bytes(b"tested executable")
        app.chmod(0o755)
        with tarfile.open(self.tarball, "w:gz") as archive:
            archive.add(self.app / BUNDLE, arcname="AppFlowy")

    def execute(self, step, *, fail=False, **env):
        result = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]],
                                cwd=self.app if step is SEAL else ROOT, env=dict(self.env, **env),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, not fail, result.stderr)
        self.assertNotIn("sensitive", result.stdout + result.stderr)

    def test_only_authenticated_metadata_and_tested_bundle_are_restored(self):
        self.execute(SEAL)
        self.assertNotIn(b"sensitive", self.sealed.read_bytes())
        self.assertNotIn(b"release-linux.json", self.sealed.read_bytes())
        self.execute(RESTORE)
        paths = {MANIFEST, SUPPLEMENT / "build_flags.json", BUNDLE / "AppFlowy"}
        self.assertEqual({f.relative_to(self.out) for f in self.out.rglob("*") if f.is_file()}, paths)
        for name in paths:
            self.assertEqual((self.out / name).read_bytes(), (self.app / name).read_bytes())
        self.assertTrue(os.access(self.out / BUNDLE / "AppFlowy", os.X_OK))
        self.assertEqual((self.root / "env").read_text(), "FLUTTER_VERSION=3.44.9\n")

    def test_reject_changed_run_audience_package_or_ciphertext_before_extraction(self):
        self.execute(SEAL)
        for key, wrong in (("GITHUB_RUN_ID", "999"), ("INTERNAL_BUILD", "0"), ("RELEASE_BUNDLE", "other"),
                           ("SHOREBIRD_TOKEN", "other"), ("SHOREBIRD_TOKEN", "")):
            with self.subTest(key=key):
                self.execute(RESTORE, fail=True, **{key: wrong})
        with self.tarball.open("ab") as file:
            file.write(b"changed")
        self.execute(RESTORE, fail=True)
        self.tarball.write_bytes(self.tarball.read_bytes()[:-7])
        self.sealed.write_bytes(self.sealed.read_bytes()[1:])
        self.execute(RESTORE, fail=True)
        self.assertFalse(self.out.exists())

    def test_nothing_is_sealed_without_the_key(self):
        # Anyone can download the sealed artifact and look up every other input.
        self.execute(SEAL, fail=True, SHOREBIRD_TOKEN="")
        self.assertFalse(self.sealed.exists())

    def test_a_failed_registration_can_be_repeated(self):
        self.execute(SEAL)
        self.execute(RESTORE, GITHUB_RUN_ATTEMPT="2")
        self.assertEqual((self.out / MANIFEST).read_bytes(), (self.app / MANIFEST).read_bytes())

    def test_refuse_links_and_unrecognized_symbol_inputs(self):
        link = self.app / SUPPLEMENT / "other"
        link.symlink_to(self.app / "lib/main.dart")
        self.execute(SEAL, fail=True)
        link.unlink()
        manifest = json.loads((self.app / MANIFEST).read_bytes())
        manifest["symbols"] = [dict(path="build/shorebird/symbols/app.symbols")]
        (self.app / MANIFEST).write_text(json.dumps(manifest))
        self.execute(SEAL, fail=True)
        self.assertFalse(self.sealed.exists())


if __name__ == "__main__":
    unittest.main()
