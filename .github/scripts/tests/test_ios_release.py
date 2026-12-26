"""Exercise the iOS release step with synthetic profiles, archives and Xcode tools."""

import datetime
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
        self.app = self.archive / "Products/Applications/Fixture App.app"
        self.app.mkdir(parents=True)
        version = dict(CFBundleIdentifier=PROFILES["pp"], CFBundleShortVersionString="1.2.3", CFBundleVersion="2")
        properties = dict(version, Team="TEAM", ApplicationPath="Applications/Fixture App.app")
        metadata = dict(ArchiveVersion=2, ApplicationProperties=properties, Distributions=["sensitive"],
                        Name="Fixture App", SchemeName="Runner", CreationDate=datetime.datetime(2026, 1, 1))
        (self.archive / "Info.plist").write_bytes(plistlib.dumps(metadata))
        (self.app / "Info.plist").write_bytes(plistlib.dumps(version))
        (self.app / "Runner").write_bytes(b"archived executable")
        (self.app / "Runner").chmod(0o755)
        self.extensions = {"Widget": dict(version, CFBundleIdentifier=PROFILES["wpp"]),
                           "Share": dict(version, CFBundleIdentifier=PROFILES["spp"])}
        for name, info in self.extensions.items():
            (self.app / f"PlugIns/{name}.appex").mkdir(parents=True)
            (self.app / f"PlugIns/{name}.appex/Info.plist").write_bytes(plistlib.dumps(info))
        symbols = self.archive / "dSYMs/Runner.app.dSYM/Contents/Resources/DWARF"
        symbols.mkdir(parents=True)
        (symbols / "Runner").write_bytes(b"private symbols")
        (self.archive / "signing.log").write_text("private log")
        self.ipa = self.ios / "ipa/Fixture App.ipa"
        self.ipa.parent.mkdir()
        self.output = self.ios / "distribution/AppFlowy-1.2.3.ipa"
        self.archive_zip = self.output.with_suffix(".xcarchive.zip")
        self.options = self.root / "used.plist"
        self.project = self.root / "ios/Runner.xcodeproj/project.pbxproj"
        self.project.parent.mkdir(parents=True)
        objects = {"project": {"targets": list(PROFILES)}}
        for key, identifier in PROFILES.items():
            product = "application" if key == "pp" else "app-extension"
            objects[key] = {"isa": "PBXNativeTarget", "productType": "com.apple.product-type." + product,
                            "buildConfigurationList": key + "-configs"}
            objects[key + "-configs"] = {"buildConfigurations": [key + "-Debug", key + "-Release"]}
            for config in ("Debug", "Release"):
                objects[key + "-" + config] = {
                    "name": config,
                    "buildSettings": {"PRODUCT_BUNDLE_IDENTIFIER": identifier, "CODE_SIGN_STYLE": "Automatic",
                                      "CODE_SIGN_IDENTITY": "Apple Development", "CODE_SIGN_ENTITLEMENTS": key,
                                      "MARKETING_VERSION": "1.0", "CURRENT_PROJECT_VERSION": "1"},
                }
        self.project.write_bytes(plistlib.dumps({"rootObject": "project", "objects": objects}))
        self.export(version, self.extensions)
        for key, identifier in PROFILES.items():
            self.profile(key, identifier)
        self.stub("plutil", """
            [[ "$1 $2 $3 $4" == "-convert xml1 -o -" ]]
            cat "$5"
        """)
        self.stub("flutter", """
            [[ "$1 $2" == "build ipa" ]]
            for arg in "$@"; do
                if [[ "$arg" == --export-options-plist=* ]]; then
                    cp "${arg#*=}" "$RUNNER_TEMP/flutter-options.plist"
                fi
            done
            cp ios/Runner.xcodeproj/project.pbxproj "$RUNNER_TEMP/archive-project.plist"
            echo "sensitive compiler output ${COMPILER_ERROR:-}"
            exit "${FLUTTER_STATUS:-0}"
        """)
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
            if [[ "${!#}" == *.xcarchive/* ]]; then
                exit "${ARCHIVE_SIGNATURE_STATUS:-0}"
            fi
            exit "${SIGNATURE_STATUS:-0}"
        """)
        workflow = yaml.safe_load((GITHUB / "workflows/ios.yaml").read_text())
        self.script = next(step["run"] for step in workflow["jobs"]["build"]["steps"]
                           if step.get("name") == "Build and export signed IPA")

    def export(self, app, extensions):
        with zipfile.ZipFile(self.root / "fixture.ipa", "w") as ipa:
            ipa.writestr("Payload/Fixture App.app/Info.plist", plistlib.dumps(app))
            ipa.writestr("Payload/Fixture App.app/Runner", b"exported executable")
            for name, info in extensions.items():
                ipa.writestr(f"Payload/Fixture App.app/PlugIns/{name}.appex/Info.plist", plistlib.dumps(info))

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
            self.assertFalse(self.archive_zip.exists())
        else:
            self.assertEqual(result.returncode, 0, log)
            self.assertEqual(self.output.read_bytes(), (self.root / "fixture.ipa").read_bytes())
            with zipfile.ZipFile(self.archive_zip) as bundle:
                prefix = "Runner.xcarchive/Products/Applications/Fixture App.app/"
                self.assertCountEqual([name for name in bundle.namelist() if not name.endswith("/")], [
                    "Runner.xcarchive/Info.plist", prefix + "Info.plist", prefix + "Runner",
                    prefix + "PlugIns/Widget.appex/Info.plist", prefix + "PlugIns/Share.appex/Info.plist",
                ])
                info = plistlib.loads(bundle.read("Runner.xcarchive/Info.plist"))
                self.assertNotIn("Distributions", info)
                self.assertEqual(bundle.read(prefix + "Runner"), b"archived executable")
                self.assertTrue(bundle.getinfo(prefix + "Runner").external_attr >> 16 & 0o111)

    def test_flutter_ipa_needs_no_second_export(self):
        self.ipa.write_bytes((self.root / "fixture.ipa").read_bytes())
        self.build()
        self.assertFalse(self.options.exists())
        profiles = plistlib.loads((self.root / "flutter-options.plist").read_bytes())["provisioningProfiles"]
        objects = plistlib.loads((self.root / "archive-project.plist").read_bytes())["objects"]
        for key, identifier in PROFILES.items():
            settings = objects[key + "-Release"]["buildSettings"]
            self.assertEqual(settings["CODE_SIGN_STYLE"], "Manual")
            self.assertEqual(settings["DEVELOPMENT_TEAM"], "TEAM")
            self.assertEqual(settings["CODE_SIGN_IDENTITY"], "Apple Distribution")
            self.assertEqual(settings["CODE_SIGN_IDENTITY[sdk=iphoneos*]"], "Apple Distribution")
            self.assertEqual(settings["PROVISIONING_PROFILE_SPECIFIER"], profiles[identifier])
            self.assertEqual(settings["CODE_SIGN_ENTITLEMENTS"], key)
            self.assertEqual(settings["MARKETING_VERSION"], "1.2.3")
            self.assertEqual(settings["CURRENT_PROJECT_VERSION"], "2")
            debug = objects[key + "-Debug"]["buildSettings"]
            self.assertEqual(debug["CODE_SIGN_STYLE"], "Automatic")
            self.assertEqual((debug["MARKETING_VERSION"], debug["CURRENT_PROJECT_VERSION"]), ("1.0", "1"))

    def test_shorebird_uses_manual_profiles_and_keeps_exported_version(self):
        (self.root / "pubspec.lock").write_text("locked")
        (self.root / "pubspec.yaml").write_text("flutter:\n  assets:\n    - assets/\n")
        self.ipa.write_bytes((self.root / "fixture.ipa").read_bytes())
        self.stub("shorebird", """
            if [[ "$1 $2" == "releases list" ]]; then
                echo '{"status":"success","data":{"releases":[]}}'
                exit
            fi
            [[ "$1 $2" == "release ios" && "$*" == *--no-upload* ]]
            [[ "$*" == *--pub* && "$*" == *--obfuscate* && "$*" == *--split-debug-info* ]]
            [[ "$*" == *--build-name=1.2.3* && "$*" == *--build-number=2* ]]
            flutter build ipa "$@" > /dev/null
            echo '{"status":"success","data":{"app_id":"aaaa0000-1111-4222-8333-444444444444",
                "manifests":[{"platform":"ios","release_version":"1.2.3+2",
                              "path":"build/shorebird/release-ios.json"}]}}'
        """)
        self.build(SHOREBIRD_MODE="release", FLUTTER_VERSION="3.50.4", SHOREBIRD_TOKEN="sensitive",
                   INTERNAL_BUILD="0", SHOREBIRD_APP_ID="aaaa0000-1111-4222-8333-444444444444")
        options = plistlib.loads((self.root / "flutter-options.plist").read_bytes())
        self.assertFalse(options["manageAppVersionAndBuildNumber"])
        self.assertEqual(options["signingStyle"], "manual")
        self.assertCountEqual(options["provisioningProfiles"], PROFILES.values())

    def test_archive_only_exports_all_three_targets(self):
        self.build()
        self.assertEqual(self.options.read_bytes(), (self.root / "flutter-options.plist").read_bytes())
        options = plistlib.loads(self.options.read_bytes())
        self.assertEqual(options["method"], "app-store-connect")
        self.assertEqual(options["signingStyle"], "manual")
        self.assertEqual(options["signingCertificate"], "Apple Distribution")
        self.assertEqual(options["destination"], "export")
        self.assertFalse(options["uploadSymbols"])
        self.assertEqual(options["teamID"], "TEAM")
        self.assertEqual(options["provisioningProfiles"], {v: f"sensitive-{k}" for k, v in PROFILES.items()})

    def test_missing_or_multiple_archives_cannot_be_exported(self):
        saved = self.archive.rename(self.root / "saved")
        self.build("exactly one Xcode archive")
        self.ipa.write_bytes((self.root / "fixture.ipa").read_bytes())
        self.build("exactly one Xcode archive")
        saved.rename(self.archive)
        (self.archive.parent / "Other.xcarchive").mkdir()
        self.build("exactly one Xcode archive")

    def test_archive_must_be_signed_and_match_the_export(self):
        self.build("signature", ARCHIVE_SIGNATURE_STATUS="1")
        info = self.app / "Info.plist"
        values = plistlib.loads(info.read_bytes())
        values["CFBundleVersion"] = "3"
        info.write_bytes(plistlib.dumps(values))
        self.build("matching IPA")

    def test_extensions_must_have_the_version_of_the_app(self):
        app = plistlib.loads((self.app / "Info.plist").read_bytes())
        for name, original in self.extensions.items():
            archived = self.app / f"PlugIns/{name}.appex/Info.plist"
            unnumbered = {key: value for key, value in original.items() if key != "CFBundleVersion"}
            for wrong in (dict(original, CFBundleShortVersionString="1.0"), dict(original, CFBundleVersion="1"), unnumbered):
                with self.subTest(name=name, wrong=wrong):
                    archived.write_bytes(plistlib.dumps(wrong))
                    self.build("iOS extension")
                    archived.write_bytes(plistlib.dumps(original))
                    # Xcode writes the IPA separately, so check that copy too.
                    self.export(app, {**self.extensions, name: wrong})
                    self.build("iOS extension")
                    self.export(app, self.extensions)
        self.build()

    def test_rejects_private_files_and_links_inside_archived_product(self):
        for name in ("Framework.dSYM", "private.p12", "client-defines.json", "Runner.symbols", "UUID.bcsymbolmap"):
            with self.subTest(name=name):
                file = self.app / name
                file.write_bytes(b"sensitive")
                self.build("Xcode archive")
                file.unlink()
        (self.app / "link").symlink_to(self.archive / "signing.log")
        self.build("Xcode archive")

    def test_empty_or_multiple_flutter_packages_cannot_be_published(self):
        self.ipa.touch()
        self.build("exactly one nonempty IPA")
        self.ipa.write_bytes(b"fixture")
        (self.ipa.parent / "Other.ipa").write_bytes(b"fixture")
        self.build("exactly one nonempty IPA")
        self.assertFalse(self.options.exists())

    def test_invalid_profiles_fail_before_export(self):
        original = self.project.read_bytes()
        self.profile("spp", "com.example.sensitive.other")
        self.build("Release targets")
        self.profile("spp", PROFILES["pp"])
        self.build("provisioning profile")
        self.profile("spp", PROFILES["spp"], team="OTHER")
        self.build("provisioning profile")
        self.profile("spp", PROFILES["spp"], ProvisionedDevices=["sensitive-device"])
        self.build("App Store")
        (self.root / "build_spp.mobileprovision").write_bytes(b"<?xml version='1.0'?><plist>sensitive")
        self.build("provisioning profile")
        self.assertFalse(self.options.exists())
        self.assertFalse((self.root / "archive-project.plist").exists())
        self.assertEqual(self.project.read_bytes(), original)

    def test_failed_build_or_export_never_stages_an_ipa(self):
        self.build("compilation failed", FLUTTER_STATUS="1")
        self.build("App Store provisioning profiles", FLUTTER_STATUS="1",
                   COMPILER_ERROR="Provisioning profile mismatch for com.example.sensitive")
        self.assertFalse(self.options.exists())
        self.build("signing certificate", EXPORT_STATUS="1")
        self.build("exactly one nonempty IPA", SKIP_IPA="1")
        self.build("signature", SIGNATURE_STATUS="1")


if __name__ == "__main__":
    unittest.main()
