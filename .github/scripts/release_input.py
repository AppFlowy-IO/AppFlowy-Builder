"""Validate a release input privately before dispatch and again before Flutter runs."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request

APP = "frontend/appflowy_flutter/"
PLUGIN = "packages/super_native_extensions/"
JNI = "android/app/src/main/jniLibs/arm64-v8a/"
AAR = "android/app/libs/rustls-platform-verifier.aar"
# Keep the digest of every Android release that may still receive a patch.
AAR_DIGESTS = {"667292cadd8fa589229dd0f716541236a761f29b774930868d218175633830fd"}
LINUX = ("linux/flutter/dart_ffi/libdart_ffi.so", PLUGIN + "linux/libsuper_native_extensions.so")
LIBRARIES = {
    "linux-x86_64": LINUX, "linux-arm64": LINUX,
    "windows-x86_64": ("windows/flutter/dart_ffi/dart_ffi.dll",
                       PLUGIN + "windows/super_native_extensions.dll",
                       PLUGIN + "windows/super_native_extensions.dll.lib"),
    "android-arm64": (JNI + "libdart_ffi.so", JNI + "libsuper_native_extensions.so",
                      JNI + "libirondash_engine_context_native.so", AAR),
    "ios-arm64": ("packages/appflowy_backend/ios/libdart_ffi.a", PLUGIN + "ios/libsuper_native_extensions.a"),
    "macos-universal": ("packages/appflowy_backend/macos/libdart_ffi.a",
                        PLUGIN + "macos/libsuper_native_extensions.a"),
}
MAX_BYTES = 2 << 30
VERSION = r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}"
SOURCE = r"[0-9a-f]{40}"
DIGEST = r"[0-9a-f]{64}"
APP_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
PLATFORMS = {name.partition("-")[0] for name in LIBRARIES}
BLOCKED = {"rust", "rust-lib", "cargokit", "cargo.toml", "cargo.lock", "target", "build", "node_modules",
           "test", "integration_test", "credentials.json", "service-account.json", "google-services.json",
           "googleservice-info.plist", "firebase_options.dart", "key.properties", "local.properties"}
PRIVATE = re.compile(rb"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----|AIza[\w-]{33,}|"
                     rb"gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}")
BINARIES = {".a", ".so", ".dll", ".dylib", ".lib", ".aar", ".rlib", ".rmeta", ".pdb", ".dwarf",
            ".exe", ".o", ".obj", ".zip", ".jar", ".tgz", ".tar", ".gz", ".7z", ".bc", ".wasm"}


def check_name(target, name):
    parts = name.split("/")
    if (not name or re.search(r"[\\:\x00-\x1f]", name)
            or any(not p or p.endswith((" ", ".")) or (p.startswith(".") and p != ".fvmrc")
                   or p.lower() in BLOCKED for p in parts)):
        raise ValueError("Invalid release path")
    if name in ("builder.json", "LICENSE"):
        return
    if name.startswith(APP):
        if name[len(APP):] in LIBRARIES[target]:
            return
    elif not (
        target.startswith("linux-") and name.startswith("frontend/scripts/linux_distribution/")
        or target == "windows-x86_64" and name.startswith("frontend/scripts/windows_installer/")
        or target == "macos-universal" and name == "frontend/scripts/dmg_assets/AppFlowyInstallerBackground.jpg"
    ):
        raise ValueError("Unexpected release root")
    if (Path(name).suffix.lower() in BINARIES | {".rs", ".key", ".pem", ".env", ".p8", ".p12", ".keystore",
                                                ".mobileprovision", ".jks", ".pfx", ".dsym"}
            or ".so." in name.lower()):
        raise ValueError("Unexpected release file")


def validate(root, expected):
    target = expected["target"]
    if json.loads((root / "builder.json").read_bytes()) != expected:
        raise ValueError("Mismatched release identity")
    app = root / APP
    required = {"pubspec.yaml", "pubspec.lock", ".fvmrc", "lib/main.dart", *LIBRARIES[target]}
    if not all((app / name).is_file() and (app / name).stat().st_size for name in required):
        raise ValueError("Incomplete release input")
    for name in LIBRARIES[target]:
        with (app / name).open("rb") as stream:
            if name == AAR:
                if hashlib.file_digest(stream, "sha256").hexdigest() not in AAR_DIGESTS:
                    raise ValueError("Unexpected Android verifier")
                continue
            header = stream.read(64)
            if name.endswith(".so"):
                machine = b"\xb7\x00" if target.endswith("arm64") else b"\x3e\x00"
                valid = header[:7] == b"\x7fELF\x02\x01\x01" and header[16:20] == b"\x03\x00" + machine
            elif name.endswith(".dll"):
                stream.seek(int.from_bytes(header[60:64], "little"))
                valid = header[:2] == b"MZ" and stream.read(6) == b"PE\0\0\x64\x86"
            elif target == "macos-universal":
                valid = header[:8] == b"\xca\xfe\xba\xbe\x00\x00\x00\x02"
            else:
                valid = header.startswith(b"!<arch>\n")
            if not valid:
                raise ValueError("Invalid native library for release target")


def check_content(file, name):
    if file.suffix.lower() in BINARIES:
        return
    if file.stat().st_size > 128 << 20:
        raise ValueError("Oversized non-native input")
    data = file.read_bytes()
    if PRIVATE.search(data) or data.startswith((b"PK\x03\x04", b"!<arch>\n", b"\x7fELF", b"\x1f\x8b")):
        raise ValueError("Unexpected credentials or nested binary")
    if (name.endswith((".podspec", ".gradle", ".gradle.kts", "CMakeLists.txt", ".cmake", ".pbxproj"))
            and re.search(rb"cargokit|(?:^|\s)cargo\s+(?:make|build|metadata|rustc)", data, re.I | re.M)):
        raise ValueError("Rust build hook in staged Flutter project")


def unpack(archive, workspace, expected):
    # Never extract links, permissions or paths supplied by an archiver.
    seen, remaining = set(), 4 << 30
    with tempfile.TemporaryDirectory(dir=workspace) as tmp:
        root = Path(tmp)
        with tarfile.open(fileobj=archive, mode="r|gz") as bundle:
            for member in bundle:
                name = member.name
                check_name(expected["target"], name)
                if (not member.isfile() or member.issparse() or name.casefold() in seen
                        or not 0 <= member.size <= remaining or len(seen) >= 40000):
                    raise ValueError("Invalid archive member")
                seen.add(name.casefold())
                remaining -= member.size
                dest = root / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                with bundle.extractfile(member) as src, dest.open("xb") as out:
                    shutil.copyfileobj(src, out)
                check_content(dest, name)
                if name.startswith("frontend/scripts/linux_distribution/") and dest.name in {
                    "build_appimage.sh", "build_deb.sh", "postinst", "postrm", "launcher.sh"
                }:
                    dest.chmod(0o755)
        validate(root, expected)
        if (workspace / "frontend").exists() or (workspace / "frontend").is_symlink():
            raise ValueError("Unexpected pre-existing workspace")
        (root / "frontend").rename(workspace / "frontend")


def valid_build_number(number):
    return isinstance(number, str) and re.fullmatch(r"[1-9][0-9]{0,9}", number) is not None and int(number) <= 2100000000


def valid_registration(app_id, release_ids):
    # Each platform has its own version and therefore its own Shorebird release.
    return (isinstance(app_id, str) and re.fullmatch(APP_ID, app_id) is not None
            and isinstance(release_ids, dict) and bool(release_ids) and release_ids.keys() <= PLATFORMS
            and all(type(value) is int and value > 0 for value in release_ids.values())
            and len(set(release_ids.values())) == len(release_ids))


def check_plan(plan):
    if (set(plan) - {"shorebird"} != {"source", "version", "internal_build", "android_build_type", "bundles", "update"}
            or not re.fullmatch(SOURCE, plan["source"]) or not re.fullmatch(VERSION, plan["version"])
            or plan["internal_build"] not in ("0", "1") or plan["android_build_type"] not in ("apk", "appbundle", "both")):
        raise ValueError("Invalid release metadata")
    bundles = plan["bundles"]
    if (not isinstance(bundles, dict) or not bundles or not bundles.keys() <= LIBRARIES.keys()
            or any(not re.fullmatch(DIGEST, d) for d in bundles.values()) or len(set(bundles.values())) != len(bundles)):
        raise ValueError("Incomplete platform selection")
    patching = False
    if "shorebird" in plan:
        settings = plan["shorebird"]
        if (not isinstance(settings, dict) or settings.get("operation") not in ("release", "dry-run", "patch")
                or not valid_build_number(settings.get("android_build_number"))):
            raise ValueError("Invalid Shorebird operation or Android build number")
        fields = {"operation", "android_build_number"}
        patching = settings["operation"] != "release"
        if patching:
            fields.update(("app_id", "release_ids"))
            if (not valid_registration(settings.get("app_id"), settings.get("release_ids"))
                    or settings["release_ids"].keys() != {target.partition("-")[0] for target in bundles}):
                raise ValueError("Expected a verified Shorebird registration for each selected platform")
        if set(settings) != fields:
            raise ValueError("Unexpected Shorebird settings")
    # The native release always ships both Linux architectures. Shorebird's
    # Linux updater only supports x64, so ARM64 must never claim a patch.
    if ("linux-arm64" in bundles) != ("linux-x86_64" in bundles and not patching):
        raise ValueError("Invalid Linux platform selection")
    update = plan["update"]
    if not patching and bundles.keys() - {"ios-arm64", "android-arm64"}:
        if (not isinstance(update, dict) or set(update) != {"version", "minimum_server_version"}
                or update["version"] != plan["version"]
                or not re.fullmatch(VERSION, update["minimum_server_version"])):
            raise ValueError("Invalid update policy")
    elif update is not None:
        raise ValueError("Unexpected desktop metadata")


def publish_plan(plan, output):
    check_plan(plan)
    if plan["update"]:
        Path("desktop-update.json").write_text(json.dumps(plan["update"], indent=2) + "\n")
    for field in ("source", "version", "internal_build", "android_build_type"):
        print(f"{field}={plan[field]}", file=output)
    # Patches must target the version code on the installed binary, even when
    # a new workflow run handles the patch months after the original build.
    settings = plan.get("shorebird")
    print(f"shorebird={settings['operation'] if settings else ''}", file=output)
    print(f"build_number={settings['android_build_number'] if settings else int(time.time())}", file=output)
    registration = ""
    if settings and "release_ids" in settings:
        registration = json.dumps({key: settings[key] for key in ("app_id", "release_ids")}, separators=(",", ":"))
    print(f"registration={registration}", file=output)
    linux = {}
    for target, digest in plan["bundles"].items():
        platform, arch = target.split("-")
        value = plan["source"] + "-" + digest
        if platform == "linux":
            linux[arch] = value
        else:
            print(f"{platform}={value}", file=output)
    if linux:
        print("linux=" + json.dumps(linux, separators=(",", ":")), file=output)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def receive(target, digest, dest):
    origin = os.environ["BUILDER_BUNDLE_ORIGIN"]
    if not re.fullmatch(r"https://[a-z0-9-]+\.[a-z0-9-]+\.ts\.net", origin) or not re.fullmatch(DIGEST, digest):
        raise ValueError("Invalid release service")
    url = origin + "/builder/" + target + "/" + digest
    client = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
    # A baseline relay opens only after its private receipt has been uploaded.
    # Wait before obtaining the short-lived identity. Never retry a claim.
    for _ in range(45 if target == "manifest" else 15):
        try:
            with client.open(origin + "/builder/ready", timeout=5) as res:
                if res.status == 200 and res.read(4) == b"ok":
                    break
        except OSError:
            pass
        time.sleep(2)
    else:
        raise ValueError("Delivery service unavailable")
    endpoint = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    request = urllib.request.Request(endpoint + ("&" if "?" in endpoint else "?") +
                                     urllib.parse.urlencode({"audience": "builder-" + digest}),
                                     headers={"Authorization": "Bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
    with client.open(request, timeout=20) as res:
        identity = json.load(res)["value"]
    with client.open(urllib.request.Request(url, headers={"Authorization": "Bearer " + identity}), timeout=180) as res:
        limit = int(res.headers["Content-Length"])
        if not 0 < limit <= (16384 if target == "manifest" else MAX_BYTES):
            raise ValueError("Invalid download size")
        checksum = hashlib.sha256()
        with dest.open("xb") as out:
            while block := res.read(1024 * 1024):
                if out.tell() + len(block) > limit:
                    raise ValueError("Excess payload")
                checksum.update(block)
                out.write(block)
            if out.tell() != limit or checksum.hexdigest() != digest:
                raise ValueError("Invalid payload")


def main():
    env = os.environ
    target = env["RELEASE_TARGET"]
    with tempfile.TemporaryDirectory(dir=env["RUNNER_TEMP"]) as tmp:
        payload = Path(tmp) / "payload"
        if target == "manifest":
            receive(target, env["BUNDLE_ID"], payload)
            with open(env["GITHUB_OUTPUT"], "a") as out:
                publish_plan(json.loads(payload.read_bytes()), out)
        else:
            source, digest = env["BUNDLE_ID"].split("-")
            if target not in LIBRARIES or not re.fullmatch(SOURCE, source):
                raise ValueError("Invalid release selection")
            receive(target, digest, payload)
            with payload.open("rb") as archive:
                unpack(archive, Path.cwd(), {"source": source, "version": env["RELEASE_VERSION"],
                                            "internal_build": env["INTERNAL_BUILD"], "target": target})


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Failed to authenticate, download or validate the release input.") from None
