"""Build Shorebird baselines and stage Dart patches in verified release projects."""

import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_input import APP_ID, SOURCE, valid_registration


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


def run_cli(*args):
    # Compiler diagnostics and CLI error details can include secrets, source
    # excerpts and workflow commands. Only consume structured success responses.
    if not os.environ.get("SHOREBIRD_TOKEN"):
        raise SystemExit("::error::Missing SHOREBIRD_TOKEN.")
    env = os.environ.copy()
    if args[0] == "patch":
        # Even with --no-link the CLI records the nearest Git checkout. The
        # staged project lives under Builder, whose commit is not the app's.
        env["GIT_CEILING_DIRECTORIES"] = str(Path.cwd().parent)
    try:
        # Windows CreateProcess does not resolve the CLI's PowerShell launcher.
        command = (["pwsh", "-NoProfile", "-File", str(Path.home() / ".shorebird/bin/shorebird.ps1")]
                   if os.name == "nt" else ["shorebird"])
        # The api subcommand returns the raw response and rejects --json.
        raw = args[0] == "api"
        command.extend(args)
        if not raw:
            command.append("--json")
        result = subprocess.run(command, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
        response = json.loads(result.stdout)
        if not result.returncode and isinstance(response, dict):
            if raw:
                return response
            if response["status"] == "success" and isinstance(response["data"], dict):
                return response["data"]
    except (OSError, ValueError, TypeError, KeyError):
        pass
    raise SystemExit("::error::Shorebird command failed. Check the app, token, build and release in Shorebird.")


def release_version():
    version, number = os.environ["BUILD_VERSION"], os.environ["BUILD_NUMBER"]
    # macOS uses the marketing version as CFBundleVersion for Sparkle.
    if (not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
            or (number != version and not re.fullmatch(r"[1-9][0-9]*", number))):
        raise SystemExit("::error::Expected the exact release version and build number.")
    return f"{version}+{number}"


def prepare_macos():
    # Re-signing the universal app and its slices requires Shorebird Flutter
    # 3.47.7 or newer. Use the matching lock from the verified project.
    lock = Path("pubspec.shorebird-macos.lock")
    if not lock.is_file():
        raise SystemExit("::error::Missing the verified macOS Shorebird lockfile.")
    # Dart 3.13 needs the nullable cache fix in pdfrx_engine 0.4.7. Keep
    # AppFlowy's existing RxDart version for its pinned flutter_cache_manager.
    pubspec = Path("pubspec.yaml")
    source = pubspec.read_text()
    overrides = "\ndependency_overrides:\n"
    if source.count(overrides) != 1 or re.search(r"(?m)^  rxdart:", source):
        raise SystemExit("::error::Review the macOS Shorebird dependency overrides.")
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
    pubspec.write_text(source.replace(overrides, overrides + "  rxdart: 0.27.7\n"))
    lock.replace("pubspec.lock")
    with open(os.environ["GITHUB_ENV"], "a") as file:
        print("FLUTTER_VERSION=3.47.9", file=file)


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


def mobile_symbols_supported():
    # Use one mobile threshold covering both obfuscation map support and
    # the iOS FFI fix. Shorebird restores the baseline map when patching.
    flutter = os.environ["FLUTTER_VERSION"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", flutter):
        raise SystemExit("::error::Expected the verified Flutter SDK version.")
    return tuple(map(int, flutter.split("."))) >= (3, 50, 4)


def check_ios_crash_reporting():
    # Shorebird 1.6.162 injects --split-debug-info when the server enables
    # crash reporting, even if we omit the flag. Patched 3.44.9 apps can
    # then crash at launch. The setting can change between builds.
    selected = app_id()
    app = run_cli("api", "GET", f"/apps/{selected}")
    if app.get("app_id") != selected or app.get("crash_reporting_enabled", False) is not False:
        raise SystemExit("::error::Verify Shorebird Crash Reporting is off for this iOS Flutter version.")


def build_flags(platform, *, release=False):
    symbols = mobile_symbols_supported()
    flags = [f"--dart-define-from-file={Path(os.environ['RUNNER_TEMP']) / 'client-defines.json'}",
             "--dart-define=APPFLOWY_SHOREBIRD=true"]
    # Windows and Linux patchers do not infer these from --release-version.
    if release or platform in ("windows", "linux"):
        flags.extend(["--build-name=" + os.environ["BUILD_VERSION"],
                      "--build-number=" + os.environ["BUILD_NUMBER"]])
    if platform in ("android", "ios") and symbols:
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
        return sorted(packages, key=lambda p: p["name"])
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit("::error::Missing or invalid resolved package configuration.") from None


def checked_build(command, platform, *args):
    lock = Path("pubspec.lock")
    verified = lock.read_bytes()
    # Mobile builds must regenerate the release plugin registrant once.
    # Reuse the verified preflight resolution when actually staging.
    use_pub = platform in ("ios", "android") and (command == "release" or "--dry-run" in args)
    packages = resolved_packages() if command == "patch" and use_pub else None
    if command == "patch" and platform == "ios" and not mobile_symbols_supported():
        check_ios_crash_reporting()
    data = run_cli(command, platform, "--pub" if use_pub else "--no-pub", *args)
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


def build_release(platform, *options):
    configure()
    data = checked_build("release", platform, "--no-upload", "--patch-signing",
                         "--flutter-version=" + os.environ["FLUTTER_VERSION"],
                         *options, *build_flags(platform, release=True))
    built = single_result(data, "manifests")
    check_target(built, platform)
    if not isinstance(built.get("path"), str) or Path(built["path"]).resolve() != manifest(platform).resolve():
        raise SystemExit("::error::Unexpected Shorebird manifest path.")
    # --no-upload keeps automatic split debug info here, even if the CLI
    # could not extract a symbol index to include in the manifest.
    if platform == "ios" and not mobile_symbols_supported() and Path("build/shorebird/symbols").exists():
        raise SystemExit("::error::Unexpected iOS split debug info. Check Shorebird Crash Reporting.")


def source_sha():
    source = os.environ.get("RELEASE_BUNDLE", "").partition("-")[0]
    if not re.fullmatch(SOURCE, source):
        raise SystemExit("::error::Expected the verified application source SHA.")
    return source


def summary(platform, outcome, *, release_id=None):
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
        print(f"### Shorebird {platform} · {outcome}\n\n"
              f"App `{app_id()}` · Release `{release_version()}` · "
              f"Flutter `{os.environ['FLUTTER_VERSION']}` · Source `{source_sha()}`", file=file)
        if release_id is not None:
            print(f"\n**Registration** `{app_id()}/{release_id}`", file=file)


def publish_release(platform):
    # The manifest references the original build outputs. Publish once,
    # after our native checks and before renaming those files.
    source = source_sha()
    path = manifest(platform)
    try:
        metadata = json.loads(path.read_bytes())
        if (path.resolve() != path.absolute() or metadata["app_id"] != app_id()
                or metadata["release_type"] != platform or metadata["release_version"] != release_version()
                or metadata["flutter_version"] != os.environ["FLUTTER_VERSION"]
                or metadata["patch_signing"]["mode"] != "managed"):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit("::error::Invalid Shorebird release manifest.") from None
    if platform == "ios" and not mobile_symbols_supported():
        if metadata.get("symbols"):
            raise SystemExit("::error::Unexpected iOS split debug info. Check Shorebird Crash Reporting.")
        check_ios_crash_reporting()
    data = run_cli("release", "--upload-from", str(path))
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
    summary(platform, "baseline published")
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


def patch(platform, dry_run):
    expected_id = registered_release_id(platform)
    configure()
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
        raise SystemExit("::error::Expected only Dart changes. Ship native and asset changes in a new release.")
    if dry_run:
        summary(platform, "Dart patch preflight passed")
        return
    data = checked_build(*args)
    staged = single_result(data, "patches")
    check_target(staged, platform)
    number = staged.get("patch_number")
    if (data.get("track") != "staging" or type(number) is not int or number < 1
            or type(staged.get("release_id")) is not int or staged["release_id"] != expected_id):
        raise SystemExit("::error::Check the patch in Shorebird before retrying.")
    summary(platform, f"patch #{number} on staging", release_id=expected_id)
    return number


if __name__ == "__main__":
    platform, *action = sys.argv[1:]
    mode = os.environ["SHOREBIRD_MODE"]
    desktop = platform in ("macos", "windows", "linux")
    if not desktop and platform not in ("ios", "android"):
        raise SystemExit("::error::Unsupported platform.")
    if platform == "macos" and action == ["prepare"] and mode in ("release", "dry-run", "patch"):
        prepare_macos()
    elif not action and mode == "release":
        publish_release(platform)
    elif desktop and action == ["build"] and mode == "release":
        build_release(platform)
    elif mode in ("dry-run", "patch") and action == (["build"] if desktop else []):
        patch(platform, dry_run=mode == "dry-run")
    else:
        raise SystemExit("::error::Unknown Shorebird operation.")
