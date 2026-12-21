"""Stage one signed iOS release, recovering an archive-only Flutter build."""

import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
from xml.parsers.expat import ExpatError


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


def export_archive(ios, runner_temp, work):
    archives = list((ios / "archive").glob("*.xcarchive"))
    if len(archives) != 1 or archives[0].is_symlink() or not archives[0].is_dir():
        raise SystemExit("::error::Flutter produced no IPA. Expected exactly one Xcode archive.")
    print("Flutter produced only an archive. Exporting with the app, widget and share profiles.")
    options = work / "ExportOptions.plist"
    options.write_bytes(plistlib.dumps(export_options(runner_temp)))
    destination = work / "ipa"
    result = subprocess.run([
        "xcodebuild", "-exportArchive", "-archivePath", archives[0].absolute(),
        "-exportPath", destination, "-exportOptionsPlist", options,
    ], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if result.returncode:
        # Xcode errors can include account names, profile details and project paths.
        output = result.stdout.lower()
        if b"certificate" in output or b"private key" in output:
            reason = "Check the Apple Distribution signing certificate and private key."
        elif b"profile" in output or b"entitlement" in output:
            reason = "Check the three App Store provisioning profiles and entitlements."
        else:
            reason = "Check the archive and manual App Store signing settings."
        raise SystemExit(f"::error::Xcode IPA export failed (exit {result.returncode}). {reason}")
    return list(destination.glob("*.ipa"))


def stage_ipa():
    ios = Path("build/ios")
    runner_temp = Path(os.environ["RUNNER_TEMP"])
    with tempfile.TemporaryDirectory(dir=runner_temp) as directory:
        work = Path(directory)
        packages = list((ios / "ipa").glob("*.ipa")) or export_archive(ios, runner_temp, work)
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
        subprocess.run(["codesign", "--verify", "--deep", "--strict", "-R=anchor apple generic", apps[0]],
                       capture_output=True, check=True)
        destination = ios / "distribution" / f"AppFlowy-{os.environ['BUILD_VERSION']}.ipa"
        destination.parent.mkdir(exist_ok=True)
        shutil.move(package, destination)


if __name__ == "__main__":
    try:
        stage_ipa()
    except subprocess.CalledProcessError:
        raise SystemExit("::error::Unable to verify the exported IPA payload and code signature.") from None
    except OSError:
        raise SystemExit("::error::Check iOS export tools and release output directories.") from None
