"""Build the requested Android packages without publishing private build logs."""

import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shorebird


# Only report known Gradle tasks and fixed diagnoses. Raw exceptions can quote
# signing data, client configuration, source lines or workflow commands.
TASK = re.compile(
    r"Execution failed for task ':app:(compileFlutterBuildRelease|compileReleaseKotlin|"
    r"compileReleaseJavaWithJavac|processReleaseGoogleServices|mergeReleaseNativeLibs|"
    r"mergeReleaseResources|processReleaseResources|lintVitalRelease|checkReleaseAarMetadata|"
    r"minifyReleaseWithR8|validateSigningRelease|signReleaseBundle|packageRelease|"
    r"stripReleaseDebugSymbols|assembleRelease|bundleRelease)'"
)
TRANSIENT = re.compile(
    r"SocketTimeoutException|ConnectException|UnknownHostException|Connection reset|"
    r"Received status code (?:429|502|503|504)\b|Gradle build daemon disappeared unexpectedly|"
    r"Failed to download PDFium:"
)


def failure(output):
    task = TASK.search(output)
    stage = task[1] if task else "Flutter/Gradle"
    for pattern, cause in (
        (r"package dev\.flutter\.plugins\.integration_test does not exist", "stale development plugin registration"),
        ("failed to strip debug symbols", "native library symbol stripping failed"),
        ("Failed to download PDFium:", "PDFium download failed"),
        ("No space left on device", "runner disk full"),
        ("OutOfMemoryError|Java heap space", "insufficient build memory"),
        ("No matching client found for package", "Firebase package mismatch"),
        ("keystore|key alias|failed to read key", "check the release keystore and alias"),
        ("Could not resolve|Could not download", "dependency resolution failed"),
        ("Missing classes detected while running R8", "R8 missing classes"),
        ("Android resource linking failed", "resource linking failed"),
        ("Target kernel_snapshot_program failed", "Dart compilation failed"),
    ):
        if re.search(pattern, output, re.IGNORECASE):
            return f"{stage} ({cause})"
    return stage


def build(kind, flags):
    if kind not in {"apk", "appbundle", "both"}:
        raise SystemExit("Invalid Android release format")
    if os.environ.get("SHOREBIRD_MODE") == "release":
        # An APK release also produces the AAB that Shorebird uses for patches.
        artifact = "aab" if kind == "appbundle" else "apk"
        shorebird.build_release("android", "--target-platform=android-arm64", f"--artifact={artifact}")
        return
    # The workflow already verified this dependency graph with --enforce-lockfile.
    lock = Path("pubspec.lock")
    verified = lock.read_bytes()
    for target in (("apk", "appbundle") if kind == "both" else (kind,)):
        for attempt in (1, 2):
            print(f"Building Android {target} (attempt {attempt})", flush=True)
            result = subprocess.run(["flutter", "build", target, *flags], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, errors="replace")
            if not lock.is_file() or lock.read_bytes() != verified:
                raise SystemExit("::error::Android build changed the verified pubspec.lock.")
            if result.returncode == 0:
                break
            if attempt == 1 and TRANSIENT.search(result.stdout):
                print(f"::warning::Transient failure building {target}. Retrying this format once.")
                continue
            raise SystemExit(f"::error::Android {target} failed in {failure(result.stdout)} "
                             f"(exit {result.returncode}).")


if __name__ == "__main__":
    build(sys.argv[1], sys.argv[2:])
