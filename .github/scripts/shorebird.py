"""Build Shorebird baselines and stage Dart patches in verified release projects."""

import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_input import APP_ID, SOURCE, valid_registration

# Older engines can crash iOS apps from the App Store and patched apps at launch.
MINIMUM_FLUTTER = (3, 50, 4)
# Any command that does not build may first download the CLI's own Flutter SDK.
LOOKUP_TIMEOUT = 15 * 60
UPLOAD_TIMEOUT = 30 * 60
BUILD_TIMEOUT = 120 * 60
# Refusals with one clear next step. Every other code gets the general message.
DIAGNOSES = {
    "patch_approval_required": "Shorebird now waits for an approval. Approve the request in the Shorebird console. "
                               "The patch then goes live at the requested percentage.",
    "patch_rollout_protected_channel": "This track is protected, so every increase needs its own request through "
                                       "Shorebird's API. See 'Protected tracks and deployment freezes' in Shorebird's "
                                       "guide to percentage-based rollouts.",
    "patch_rollback_cache_error": "Shorebird withdrew the patch, but devices can still receive it from a cache. Start "
                                  "a new run with the same rollback.",
    "upgrade_required": "Shorebird no longer accepts this CLI version. Update the version pinned in the workflows.",
    "forbidden_role": "The Shorebird key lacks the rights for this command. Check its role in the Shorebird console.",
    "build_flags_changed": "The client settings differ from the ones this release was built with. Restore the "
                           "BUILDER_CLIENT_DEFINES_JSON and SENTRY_DSN values used for the release, then start a new "
                           "run.",
    "native_files_changed": "Native files differ from the release, and a patch can only carry Dart changes. If nobody "
                            "edited them, compare the Xcode, NDK and SDK versions with the release. Ship other changes "
                            "in a new release.",
    "assets_changed": "Assets differ from the release, and a patch can only carry Dart changes. Ship them in a new "
                      "release.",
    "link_percentage_low": "Too little of the patched app would run as compiled code, so it would be much slower. Make "
                           "the change smaller or ship it in a new release.",
}
# The CLI has no codes for these refusals. It only names the option that would override them.
REFUSED_OPTIONS = {
    "--allow-build-flag-diffs": "build_flags_changed",
    "--allow-native-diffs": "native_files_changed",
    "--allow-asset-diffs": "assets_changed",
    "assets.max_size_bytes": "assets_changed",
    "--min-link-percentage": "link_percentage_low",
}


class CommandFailed(SystemExit):
    """A Shorebird command failed. The reason is a checked code, never the CLI's text."""

    def __init__(self, message, reason=None):
        super().__init__(message)
        self.reason = reason


def app_id():
    env = os.environ
    internal = env.get("INTERNAL_BUILD")
    if internal not in ("0", "1"):
        raise SystemExit("::error::Unknown Shorebird build audience.")
    public_id = env.get("SHOREBIRD_APP_ID", "").lower()
    internal_id = env.get("SHOREBIRD_INTERNAL_APP_ID", "").lower()
    selected = internal_id if internal == "1" else public_id
    if not re.fullmatch(APP_ID, selected):
        raise SystemExit("::error::Configure the Shorebird app UUID for this build audience.")
    if public_id == internal_id:
        raise SystemExit("::error::Use separate internal and external Shorebird apps.")
    return selected


def failure_reason(response):
    error = response.get("error") if isinstance(response, dict) else None
    if not isinstance(error, dict):
        return None
    advice = f"{error.get('message')} {error.get('hint')}"
    for option, reason in REFUSED_OPTIONS.items():
        if option in advice:
            return reason
    for code in (error.get("api_code"), error.get("code")):
        if isinstance(code, str) and re.fullmatch("[a-z][a-z0-9_]{0,63}", code):
            return code
    return None


def run_limited(command, *, timeout, **options):
    if os.name != "nt":
        # The launcher replaces itself with the CLI, so this limit ends the CLI.
        return subprocess.run(command, timeout=timeout, **options)
    # PowerShell starts the CLI as a child. Ending only PowerShell would leave the
    # CLI running, and it would keep this script waiting for more output.
    with subprocess.Popen(command, **options) as process:
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            raise
    return subprocess.CompletedProcess(command, process.returncode, output)


def run_cli(*args, timeout=5 * 60):
    # Compiler diagnostics and CLI error details can include secrets, source
    # excerpts and workflow commands. Only consume structured success responses
    # and the codes of structured errors.
    if not os.environ.get("SHOREBIRD_TOKEN"):
        raise SystemExit("::error::Missing SHOREBIRD_TOKEN. Set up this repository's shorebird-release environment as "
                         "the README describes, then start a new run.")
    env = os.environ.copy()
    if args[0] == "patch":
        # Even with --no-link the CLI records the nearest Git checkout. The
        # staged project lives under Builder, whose commit is not the app's.
        env["GIT_CEILING_DIRECTORIES"] = str(Path.cwd().parent)
    # Windows CreateProcess does not resolve the CLI's PowerShell launcher.
    command = (["pwsh", "-NoProfile", "-File", str(Path.home() / ".shorebird/bin/shorebird.ps1")]
               if os.name == "nt" else ["shorebird"])
    # A reply can also get lost after the server made the change.
    if args[0] == "patches" and args[1] not in ("info", "list"):
        advice = "whether the change was applied"
    elif args[0] == "patch" and "--dry-run" not in args:
        advice = "whether the patch was created"
    else:
        advice = "the app, token, build, release and service status"
    response = None
    try:
        result = run_limited([*command, *args, "--json"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=env, timeout=timeout)
        response = json.loads(result.stdout)
        if not result.returncode and response["status"] == "success" and isinstance(response["data"], dict):
            return response["data"]
    except subprocess.TimeoutExpired:
        raise CommandFailed(f"::error::Shorebird did not finish within {timeout // 60} minutes. "
                            f"Check {advice} in Shorebird before you try again.") from None
    except (OSError, ValueError, TypeError, KeyError):
        pass
    reason = failure_reason(response)
    message = DIAGNOSES.get(reason, f"Shorebird command failed. Check {advice} in Shorebird before you try again.")
    raise CommandFailed(f"::error::{message}" + (f" ({reason})" if reason else ""), reason)


def release_version():
    version, number = os.environ["BUILD_VERSION"], os.environ["BUILD_NUMBER"]
    # macOS uses the marketing version as CFBundleVersion for Sparkle.
    if (not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
            or (number != version and not re.fullmatch(r"[1-9][0-9]*", number))):
        raise SystemExit("::error::Expected the exact release version and build number.")
    return f"{version}+{number}"


def supported(flutter):
    if not isinstance(flutter, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", flutter):
        raise SystemExit("::error::Expected the verified Flutter SDK version.")
    return tuple(map(int, flutter.split("."))) >= MINIMUM_FLUTTER


def check_sdk(platform):
    # Only Android ships Shorebird builds with the app's own SDK. The prepare
    # step selects the newer one for every other platform.
    if platform != "android" and not supported(os.environ["FLUTTER_VERSION"]):
        raise SystemExit("::error::Shorebird needs Flutter 3.50.4 or newer on this platform. Check that the step "
                         "that prepares the Shorebird build ran.")


def prepare(platform):
    # Check everything before the first change to the verified project.
    try:
        flutter = json.loads(Path(".fvmrc").read_bytes())["flavors"]["shorebird"]
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit("::error::The app's .fvmrc names no shorebird flavor. Add it in the app repository.") from None
    if not supported(flutter):
        raise SystemExit("::error::Shorebird needs Flutter 3.50.4 or newer on this platform. Raise the shorebird "
                         "flavor in the app's .fvmrc.")
    lock = Path("pubspec.shorebird.lock")
    if not lock.is_file():
        raise SystemExit("::error::The verified project has no pubspec.shorebird.lock. Add it in the app repository.")
    if platform == "macos":
        allow_intel_patches()
    lock.replace("pubspec.lock")
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as file:
        print("FLUTTER_VERSION=" + flutter, file=file)


def allow_intel_patches():
    path = Path("macos/Runner/Release.entitlements")
    original = path.read_bytes()
    entitlements = plistlib.loads(original)
    if entitlements.get("com.apple.security.network.client") is not True:
        raise SystemExit("::error::Missing the macOS client networking entitlement.")
    # Intel patches require executable memory. Preserve the original policy
    # for nested code when the main app is re-signed with Developer ID.
    (Path(os.environ["RUNNER_TEMP"]) / "nested.entitlements").write_bytes(original)
    entitlements["com.apple.security.cs.allow-unsigned-executable-memory"] = True
    path.write_bytes(plistlib.dumps(entitlements))


def configure():
    # Keep ordinary Flutter builds free of Shorebird assets and configuration.
    # This project is the temporary copy verified by the release-input action.
    selected = app_id()
    release_version()
    pubspec = Path("pubspec.yaml")
    source = pubspec.read_text(encoding="utf-8")
    assets = "  assets:\n"
    if (source.count("\n" + assets) != 1 or "shorebird.yaml" in source
            or not re.search(r"(?m)^flutter:\n(?:[ \t].*\n|\n)*?^  assets:\n", source)):
        raise SystemExit("::error::Expected one Flutter asset list in the verified pubspec.")
    with Path("shorebird.yaml").open("x") as config:
        config.write(f"app_id: {selected}\nauto_update: false\npatch_verification: strict\n"
                     "assets:\n  max_size_bytes: 0\n")
    pubspec.write_text(source.replace("\n" + assets, "\n" + assets + "    - shorebird.yaml\n"), encoding="utf-8")


def build_flags(platform, *, release=False):
    # PowerShell splits --name=D:\path at the colon, so pass the path separately.
    # A fix may use an icon the release did not. Shorebird patches cannot
    # change assets, so every release keeps the whole icon font.
    flags = ["--dart-define-from-file", str(Path(os.environ["RUNNER_TEMP"]) / "client-defines.json"),
             "--dart-define=APPFLOWY_SHOREBIRD=true", "--no-tree-shake-icons"]
    # Windows and Linux patchers do not infer these from --release-version.
    if release or platform in ("windows", "linux"):
        flags.extend(["--build-name=" + os.environ["BUILD_VERSION"],
                      "--build-number=" + os.environ["BUILD_NUMBER"]])
    # Shorebird restores the release's obfuscation map when patching. Android
    # follows as soon as the app's own SDK supports that.
    if platform in ("android", "ios") and supported(os.environ["FLUTTER_VERSION"]):
        flags.append("--split-debug-info=./debug_info")
        if release:
            flags.append("--obfuscate")
    return flags


def resolved_packages():
    # The patch CLI restores pubspec.lock on exit, even when pub selected
    # different packages. Inspect the compiler's actual package mappings.
    try:
        config = json.loads(Path(".dart_tool/package_config.json").read_bytes())
        packages = config["packages"]
        if (config["configVersion"] != 2 or not isinstance(packages, list) or not packages
                or any(not isinstance(p[field], str) or not p[field]
                       for p in packages for field in ("name", "rootUri"))):
            raise ValueError
        # The CLI builds a patch with the release's own Flutter revision. That one
        # is in another folder once Shorebird has rebuilt the version in place.
        sdk = f"{config.get('flutterRoot')}/"
        return sorted((dict(p, rootUri=p["rootUri"].replace(sdk, "sdk:/")) for p in packages),
                      key=lambda p: p["name"])
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit("::error::Missing or invalid resolved package configuration.") from None


def checked_build(command, platform, *args):
    lock = Path("pubspec.lock")
    verified = lock.read_bytes()
    # A release build leaves out plugins that only tests use, so every release
    # and preflight must regenerate the plugin list. A preflight also resolves
    # the packages with the release's own Flutter revision. Staging reuses both.
    use_pub = command == "release" or "--dry-run" in args
    packages = resolved_packages() if command == "patch" and use_pub else None
    data = run_cli(command, platform, "--pub" if use_pub else "--no-pub", *args, timeout=BUILD_TIMEOUT)
    if not lock.is_file() or lock.read_bytes() != verified:
        raise SystemExit("::error::Shorebird build changed the verified pubspec.lock.")
    if packages is not None and packages != resolved_packages():
        raise SystemExit("::error::Shorebird preflight changed the verified dependency resolution.")
    if data.get("app_id") != app_id():
        raise SystemExit("::error::Unexpected Shorebird app.")
    return data


def check_target(result, platform):
    if (not isinstance(result, dict) or result.get("platform") != platform
            or result.get("release_version") != release_version()):
        raise SystemExit("::error::Shorebird returned a different release or platform.")


def single_result(data, key):
    entries = data.get(key)
    if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
        raise SystemExit("::error::Expected one Shorebird result for this platform.")
    return entries[0]


def manifest(platform):
    suffix = "-x64" if platform == "windows" else ""
    return Path("build/shorebird") / f"release-{platform}{suffix}.json"


def active_release(platform):
    """Find this version in Shorebird, if the platform is already registered."""
    # Other platforms may already be registered. One lost connection must not
    # leave this one out. A refusal with a known cause would only repeat.
    for attempt in (1, 2, 3):
        try:
            data = run_cli("releases", "list", "--app-id=" + app_id(), timeout=LOOKUP_TIMEOUT)
            break
        except CommandFailed as error:
            if attempt == 3 or error.reason in DIAGNOSES:
                raise
        print(f"::warning::Shorebird did not answer lookup {attempt} of 3. Trying again.", flush=True)
        time.sleep(30 * attempt)
    try:
        found = [release for release in data["releases"] if release["version"] == release_version()
                 and release["platforms"].get(platform, {}).get("status") == "active"]
    except (AttributeError, KeyError, TypeError):
        raise SystemExit("::error::Unexpected list of releases. Check the app in Shorebird.") from None
    return found[0] if found else None


def refuse_registered(platform):
    if active_release(platform):
        raise SystemExit(f"::error::{platform} {release_version()} is already registered in Shorebird. Delete that "
                         "registration only if nobody received the build. Otherwise release a new version.")


def flutter_warning(release):
    """Return a warning if Shorebird marked this release's Flutter version as faulty."""
    issue = release.get("flutter_revision_issue")
    if not isinstance(issue, dict):
        return None
    # A mark can name the platforms it affects. Its description is free text.
    affected, shipped = issue.get("platforms"), release.get("platforms")
    if isinstance(affected, list) and shipped and not any(platform in affected for platform in shipped):
        return None
    fixed = issue.get("fixed_in_version")
    known = isinstance(fixed, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", fixed)
    return ("::warning::Shorebird lists a known problem with the Flutter version of this release. Read it in the "
            "Shorebird console. Patches cannot fix it. " +
            (f"Ship a new release with Flutter {fixed} or newer." if known else "Ship a new release once it is fixed."))


def build_release(platform, *options):
    check_sdk(platform)
    # This also proves the key and its access to the app before a long build.
    refuse_registered(platform)
    configure()
    data = checked_build("release", platform, "--no-upload", "--patch-signing",
                         "--flutter-version=" + os.environ["FLUTTER_VERSION"],
                         *options, *build_flags(platform, release=True))
    built = single_result(data, "manifests")
    check_target(built, platform)
    if not isinstance(built.get("path"), str) or Path(built["path"]).resolve() != manifest(platform).resolve():
        raise SystemExit("::error::Unexpected Shorebird manifest path.")


def source_sha():
    source = os.environ.get("RELEASE_BUNDLE", "").partition("-")[0]
    if not re.fullmatch(SOURCE, source):
        raise SystemExit("::error::Expected the verified application source SHA.")
    return source


def xcode_version():
    # An Xcode update alone changes native files, which blocks later patches.
    try:
        output = subprocess.run(["xcodebuild", "-version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, timeout=60).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    line = output.partition("\n")[0]
    return line if re.fullmatch(r"Xcode [0-9]+(\.[0-9]+)*", line) else None


def summary(platform, outcome, *, revision=None, linked=None, release_id=None):
    # Shorebird can rebuild a Flutter version in place. Only the revision
    # tells two such engines apart.
    facts = [f"App `{app_id()}`", f"Release `{release_version()}`",
             f"Flutter `{os.environ['FLUTTER_VERSION']}`" + (f" (`{revision}`)" if revision else "")]
    if platform in ("ios", "macos") and (xcode := xcode_version()):
        facts.append(xcode)
    if linked is not None:
        facts.append(f"{linked}% runs as compiled code")
    facts.append(f"Source `{source_sha()}`")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
        print(f"### Shorebird {platform} · {outcome}\n\n" + " · ".join(facts), file=file)
        if release_id is not None:
            print(f"\n**Registration** `{app_id()}/{release_id}`", file=file)


def upload(platform, path):
    # Repeating an unfinished upload is safe. The connection can also drop
    # after Shorebird registered the release, so look before each new attempt.
    for attempt in (1, 2, 3):
        try:
            return run_cli("release", "--upload-from", str(path), timeout=UPLOAD_TIMEOUT)
        except CommandFailed as error:
            failure = error
        print(f"::warning::Shorebird upload {attempt} of 3 did not finish. Checking the release.", flush=True)
        try:
            release = active_release(platform)
        except CommandFailed:
            release = None
        if release:
            return {"app_id": release.get("app_id"), "platforms": [platform], "releases": [release]}
        if attempt < 3:
            time.sleep(30 * attempt)
    raise failure


def publish_release(platform):
    # The manifest references the original build outputs, so they must still
    # be in place. Register only after every selected platform has passed.
    source = source_sha()
    check_sdk(platform)
    path = manifest(platform)
    try:
        metadata = json.loads(path.read_bytes())
        if (path.resolve() != path.absolute() or metadata["app_id"] != app_id()
                or metadata["release_type"] != platform or metadata["release_version"] != release_version()
                or metadata["flutter_version"] != os.environ["FLUTTER_VERSION"]
                or metadata["patch_signing"]["mode"] != "managed"
                or not re.fullmatch("[0-9a-f]{40}", metadata["flutter_revision"])):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit("::error::Invalid Shorebird release manifest.") from None
    refuse_registered(platform)
    data = upload(platform, path)
    release = single_result(data, "releases")
    release_id = release.get("id")
    if (data.get("app_id") != app_id() or data.get("platforms") != [platform]
            or release.get("app_id") != app_id() or release.get("version") != release_version()
            or type(release_id) is not int or release_id < 1):
        raise SystemExit("::error::Check the published release in Shorebird before retrying.")
    registration = {"app_id": app_id(), "release_id": release_id, "version": release_version(),
                    "platform": platform, "source": source}
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("registration=" + json.dumps(registration, separators=(",", ":")), file=output)
    summary(platform, "baseline published", revision=metadata["flutter_revision"])
    if warning := flutter_warning(release):
        print(warning, flush=True)
    return registration


def registered_release_id(platform):
    # Version strings can be reused after deletion and the configured app
    # can change. Only the original publication identifies the shipped binary.
    try:
        registration = json.loads(os.environ["SHOREBIRD_REGISTRATION"])
        if (not isinstance(registration, dict) or set(registration) != {"app_id", "release_ids"}
                or registration["app_id"] != app_id()
                or not valid_registration(registration["app_id"], registration["release_ids"])):
            raise ValueError
        return registration["release_ids"][platform]
    except (KeyError, TypeError, ValueError):
        raise SystemExit("::error::Expected the original Shorebird registration for this app and platform.") from None


def minimum_link_percentage():
    value = os.environ.get("SHOREBIRD_MIN_LINK_PERCENTAGE") or "90"
    if not re.fullmatch("[1-9][0-9]{1,2}", value) or not 20 <= int(value) <= 100:
        raise SystemExit("::error::Set the repository variable SHOREBIRD_MIN_LINK_PERCENTAGE to a whole number "
                         "from 20 to 100.")
    return int(value)


def link_percentage(preflight, minimum):
    # Only Apple platforms report how much of the app still runs as the
    # release's compiled code. The rest is interpreted, which is slower.
    linked = preflight.get("link_percentage")
    if linked is None:
        return None
    if type(linked) not in (int, float) or not 0 <= linked <= 100:
        raise SystemExit("::error::Shorebird returned an invalid link percentage.")
    # Round down as the CLI does, so 89.96 does not read as 90.0.
    linked = int(linked * 10) / 10
    if linked < minimum:
        raise SystemExit(f"::error::Only {linked}% of the patched app would run as compiled code, so it would be "
                         f"slower. SHOREBIRD_MIN_LINK_PERCENTAGE asks for {minimum}%. Make the change smaller or ship "
                         "it in a new release.")
    return linked


def changed_files(preflight):
    """Name the native files and assets that keep a patch from being Dart only."""
    try:
        names = [name for group in (preflight.get("skipped_native_files") or {}).values() for name in group]
        names += [asset["key"] for field in ("assets", "ignored_assets") for asset in preflight.get(field) or ()]
    except (AttributeError, KeyError, TypeError):
        return ""
    safe = [name for name in names if isinstance(name, str) and re.fullmatch(r"[\w./ -]{1,200}", name, re.ASCII)]
    return ", ".join(safe[:10])


def patch(platform, dry_run):
    expected_id = registered_release_id(platform)
    check_sdk(platform)
    minimum = minimum_link_percentage()
    configure()
    release = active_release(platform)
    if release is None or type(release.get("id")) is not int or release["id"] != expected_id:
        raise SystemExit("::error::Shorebird has no active release that matches the shipped binary. "
                         "Check the registration in Shorebird.")
    if warning := flutter_warning(release):
        print(warning, flush=True)
    # Use the release's exact build, architecture and obfuscation map.
    # Patch builds never need a distributable IPA, APK or their signing keys.
    args = ["patch", platform, "--release-version=" + release_version(), "--track=staging",
            "--no-link", *build_flags(platform)]
    if platform == "ios":
        args.append("--no-codesign")
    preflight = checked_build(*args, "--dry-run")
    check_target(preflight, platform)
    if type(preflight.get("release_id")) is not int or preflight["release_id"] != expected_id:
        raise SystemExit("::error::Shorebird preflight resolved a different release from the shipped binary.")
    if (preflight.get("dry_run") is not True or preflight.get("asset_count", 0) != 0
            or any(preflight.get(key) for key in ("skipped_native_files", "assets", "ignored_assets"))):
        names = changed_files(preflight)
        detail = (f" These files differ from the release: {names}. If nobody edited them, compare the Xcode and "
                  "SDK versions with the release." if names else "")
        raise SystemExit(f"::error::Expected only Dart changes.{detail} Ship other changes in a new release.")
    linked = link_percentage(preflight, minimum)
    if dry_run:
        summary(platform, "Dart patch preflight passed", linked=linked)
        return
    data = checked_build(*args)
    staged = single_result(data, "patches")
    check_target(staged, platform)
    number = staged.get("patch_number")
    if (data.get("track") != "staging" or type(number) is not int or number < 1
            or type(staged.get("release_id")) is not int or staged["release_id"] != expected_id):
        raise SystemExit("::error::Check the patch in Shorebird before retrying.")
    summary(platform, f"patch #{number} on staging", linked=linked, release_id=expected_id)
    return number


if __name__ == "__main__":
    platform, *action = sys.argv[1:]
    mode = os.environ["SHOREBIRD_MODE"]
    desktop = platform in ("macos", "windows", "linux")
    if not desktop and platform not in ("ios", "android"):
        raise SystemExit("::error::Unsupported platform.")
    if platform != "android" and action == ["prepare"] and mode in ("release", "dry-run", "patch"):
        prepare(platform)
    elif not action and mode == "release":
        publish_release(platform)
    elif desktop and action == ["build"] and mode == "release":
        build_release(platform)
    elif mode in ("dry-run", "patch") and action == (["build"] if desktop else []):
        patch(platform, dry_run=mode == "dry-run")
    else:
        raise SystemExit("::error::Unknown Shorebird operation.")
