"""Export a signed IPA and its Xcode archive without the debug symbols."""

import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
from xml.parsers.expat import ExpatError
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shorebird
from verify_release_payload import check_name


def export_options(runner_temp):
    # Flutter's automatic options omit the extension profiles. Derive the
    # mapping from Apple's signed profiles without logging any identifiers.
    profiles = {}
    team = None
    for role, name in (("app", "build_pp"), ("widget", "build_wpp"), ("share", "build_spp")):
        try:
            data = subprocess.check_output(
                ["security", "cms", "-D", "-i", runner_temp / f"{name}.mobileprovision"],
                stderr=subprocess.DEVNULL,
            )
            profile = plistlib.loads(data)
            profile_team, = profile["TeamIdentifier"]
            entitlements = profile["Entitlements"]
            prefix, identifier = entitlements["application-identifier"].split(".", 1)
            uuid = profile["UUID"]
            values = (prefix, identifier, profile_team, uuid)
            if (not all(isinstance(value, str) and value for value in values) or "*" in identifier
                    or identifier in profiles or uuid in profiles.values()
                    or team is not None and team != profile_team):
                raise ValueError
            if (entitlements.get("get-task-allow") or profile.get("ProvisionedDevices")
                    or profile.get("ProvisionsAllDevices")):
                raise SystemExit(f"::error::The {role} provisioning profile must support App Store distribution.")
        except (AttributeError, KeyError, TypeError, ValueError, OSError, ExpatError,
                subprocess.CalledProcessError, plistlib.InvalidFileException):
            raise SystemExit(f"::error::Check the {role} provisioning profile, bundle ID and signing team.") from None
        team = profile_team
        profiles[identifier] = uuid
    return {
        "method": "app-store-connect",
        "destination": "export",
        "teamID": team,
        "signingStyle": "manual",
        "signingCertificate": "Apple Distribution",
        "provisioningProfiles": profiles,
        "uploadSymbols": False,
    }


def configure_archive_signing(options):
    # Export options take effect only after the archive. Override development
    # signing in the staged app and extensions, leaving other targets alone.
    project = Path("ios/Runner.xcodeproj/project.pbxproj")
    profiles = options["provisioningProfiles"]
    try:
        data = subprocess.check_output(["plutil", "-convert", "xml1", "-o", "-", project],
                                       stderr=subprocess.DEVNULL)
        plist = plistlib.loads(data)
        objects = plist["objects"]
        matched = set()
        for key in objects[plist["rootObject"]]["targets"]:
            target = objects[key]
            if target.get("productType") not in {"com.apple.product-type.application",
                                                "com.apple.product-type.app-extension"}:
                continue
            configs = objects[target["buildConfigurationList"]]["buildConfigurations"]
            settings, = [objects[c]["buildSettings"] for c in configs if objects[c]["name"] == "Release"]
            identifier = settings["PRODUCT_BUNDLE_IDENTIFIER"]
            if identifier in matched:
                raise ValueError
            matched.add(identifier)
            settings["DEVELOPMENT_TEAM"] = options["teamID"]
            settings["CODE_SIGN_STYLE"] = "Manual"
            settings["CODE_SIGN_IDENTITY"] = options["signingCertificate"]
            settings["CODE_SIGN_IDENTITY[sdk=iphoneos*]"] = options["signingCertificate"]
            settings["PROVISIONING_PROFILE_SPECIFIER"] = profiles[identifier]
            # Extensions must match the app. Xcode corrects their fixed numbers
            # only if it may renumber the app too, which would stop its patches.
            settings["MARKETING_VERSION"] = os.environ["BUILD_VERSION"]
            settings["CURRENT_PROJECT_VERSION"] = os.environ["BUILD_NUMBER"]
        if matched != profiles.keys():
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError, ExpatError,
            subprocess.CalledProcessError, plistlib.InvalidFileException):
        raise SystemExit("::error::Check the iOS Release targets and matching provisioning profiles.") from None
    project.write_bytes(plistlib.dumps(plist, sort_keys=False))


def run_build(stage, command):
    # Both Flutter and Xcode can quote private identifiers and paths.
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if not result.returncode:
        return
    output = result.stdout.lower()
    if b"certificate" in output or b"private key" in output:
        reason = "Check the Apple Distribution signing certificate and private key."
    elif b"profile" in output or b"entitlement" in output:
        reason = "Check the three App Store provisioning profiles and entitlements."
    elif b"no space left on device" in output:
        reason = "Runner disk full."
    elif b"target kernel_snapshot_program failed" in output:
        reason = "Dart compilation failed."
    else:
        reason = "Check the iOS release settings and build inputs."
    raise SystemExit(f"::error::{stage} failed (exit {result.returncode}). {reason}")


def find_archive(ios):
    archives = list((ios / "archive").glob("*.xcarchive"))
    if len(archives) != 1 or archives[0].is_symlink() or not archives[0].is_dir():
        raise SystemExit("::error::Expected exactly one Xcode archive.")
    return archives[0].resolve()


def export_archive(archive, options, work):
    print("Flutter produced only an archive. Exporting with the app, widget and share profiles.")
    destination = work / "ipa"
    run_build("Xcode IPA export", [
        "xcodebuild", "-exportArchive", "-archivePath", archive,
        "-exportPath", destination, "-exportOptionsPlist", options,
    ])
    return list(destination.glob("*.ipa"))


def verify_signature(app):
    subprocess.run(["codesign", "--verify", "--deep", "--strict", "-R=anchor apple generic", app],
                   capture_output=True, check=True)


def package_archive(archive, exported_app, signing, destination):
    # Xcode can re-sign the export. Verify the archived product independently
    # and keep the original bundle intact so Organizer can distribute it.
    try:
        app, = (archive / "Products/Applications").glob("*.app")
        info = archive / "Info.plist"
        if (app.resolve(strict=True) != app or not app.is_dir() or info.is_symlink()
                or (app / "Info.plist").is_symlink()):
            raise ValueError
        metadata = plistlib.loads(info.read_bytes())
        properties = metadata["ApplicationProperties"]
        archived = plistlib.loads((app / "Info.plist").read_bytes())
        exported = plistlib.loads((exported_app / "Info.plist").read_bytes())
        if (properties["ApplicationPath"] != f"Applications/{app.name}"
                or properties["Team"] != signing["teamID"]
                or archived["CFBundleIdentifier"] not in signing["provisioningProfiles"]
                or archived["CFBundleShortVersionString"] != os.environ["BUILD_VERSION"]
                or archived["CFBundleVersion"] != os.environ["BUILD_NUMBER"]):
            raise ValueError
        for field in ("CFBundleIdentifier", "CFBundleShortVersionString", "CFBundleVersion"):
            if not properties[field] == archived[field] == exported[field]:
                raise ValueError
        for extension in (*app.rglob("*.appex"), *exported_app.rglob("*.appex")):
            built = plistlib.loads((extension / "Info.plist").read_bytes())
            if any(built.get(field) != archived[field] for field in ("CFBundleShortVersionString", "CFBundleVersion")):
                raise SystemExit("::error::An iOS extension has a different version or build number than the app. Remove "
                                 "fixed numbers from its Info.plist, so that it takes those of the release.")
        verify_signature(app)

        # Include only the product and Xcode's archive metadata. dSYMs, build
        # logs and local distribution history must stay on the runner.
        public_fields = ("ArchiveVersion", "ApplicationProperties", "CreationDate", "Name", "SchemeName")
        public_info = {key: metadata[key] for key in public_fields}
        with zipfile.ZipFile(destination, "x", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("Runner.xcarchive/Info.plist", plistlib.dumps(public_info))
            for entry in app.rglob("*"):
                if (entry.is_symlink() or not (entry.is_file() or entry.is_dir())
                        or entry.name.casefold().endswith((".symbols", ".bcsymbolmap", ".debug.dylib"))):
                    raise ValueError
                path = entry.relative_to(archive).as_posix()
                check_name(path)
                bundle.write(entry, f"Runner.xcarchive/{path}")
    except (AttributeError, KeyError, TypeError, ValueError, ExpatError, plistlib.InvalidFileException):
        raise SystemExit("::error::Check the Xcode archive, its contents and matching IPA.") from None


def build_ipa(flags):
    ios = Path("build/ios")
    runner_temp = Path(os.environ["RUNNER_TEMP"])
    with tempfile.TemporaryDirectory(dir=runner_temp) as directory:
        work = Path(directory)
        signing = export_options(runner_temp)
        use_shorebird = os.environ.get("SHOREBIRD_MODE") == "release"
        if use_shorebird:
            signing["manageAppVersionAndBuildNumber"] = False
        configure_archive_signing(signing)
        options = work / "ExportOptions.plist"
        options.write_bytes(plistlib.dumps(signing))
        export_flag = f"--export-options-plist={options}"
        if use_shorebird:
            shorebird.build_release("ios", export_flag)
        else:
            run_build("Flutter iOS release compilation", ["flutter", "build", "ipa", export_flag, *flags])
        archive = find_archive(ios)
        packages = list((ios / "ipa").glob("*.ipa")) or export_archive(archive, options, work)
        if (len(packages) != 1 or packages[0].is_symlink() or not packages[0].is_file()
                or not packages[0].stat().st_size):
            raise SystemExit("::error::Expected exactly one nonempty IPA after iOS export.")
        package, = packages
        # Verify the actual export, which Xcode can re-sign after archiving.
        subprocess.run(["unzip", "-q", package, "Payload/*", "-d", work],
                       stdin=subprocess.DEVNULL, capture_output=True, check=True)
        apps = list((work / "Payload").glob("*.app"))
        if len(apps) != 1 or apps[0].is_symlink() or not (apps[0] / "Info.plist").is_file():
            raise SystemExit("::error::Expected one application in the IPA payload.")
        verify_signature(apps[0])
        archive_zip = work / "archive.zip"
        package_archive(archive, apps[0], signing, archive_zip)
        destination = ios / "distribution" / f"AppFlowy-{os.environ['BUILD_VERSION']}.ipa"
        destination.parent.mkdir(exist_ok=True)
        shutil.move(archive_zip, destination.with_suffix(".xcarchive.zip"))
        shutil.move(package, destination)


if __name__ == "__main__":
    try:
        build_ipa(sys.argv[1:])
    except subprocess.CalledProcessError:
        raise SystemExit("::error::Unable to verify the iOS payload or code signature.") from None
    except OSError:
        raise SystemExit("::error::Check iOS export tools and release output directories.") from None
