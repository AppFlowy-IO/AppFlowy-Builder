"""Carry only the Linux release manifest and its supplement across the smoke tests."""

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tarfile

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


MANIFEST = Path("build/shorebird/release-linux.json")
SUPPLEMENT = Path("build/linux/shorebird")
BUNDLE = Path("build/linux/x64/release/bundle")


def handoff(tarball):
    # Use a separate key for this exact build and run. The draft upload
    # and the smoke jobs all consume this same immutable tarball artifact.
    token = os.environ["SHOREBIRD_TOKEN"]
    if not token or os.environ["GITHUB_RUN_ATTEMPT"] != "1":
        raise ValueError("Linux registration requires the first release attempt")
    identity = [os.environ[key] for key in ("GITHUB_REPOSITORY", "GITHUB_RUN_ID", "RELEASE_BUNDLE",
                                            "INTERNAL_BUILD", "BUILD_VERSION", "BUILD_NUMBER")]
    info = b"shorebird-linux-registration-v1:" + json.dumps(identity).encode()
    with tarball.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").digest()
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=digest, info=info).derive(token.encode())
    return Fernet(base64.urlsafe_b64encode(key))


def seal(cipher, output):
    # The pinned CLI has one Linux artifact and no Linux symbol indexes.
    # Never collect a project tree, a directory of manifests or debug info.
    metadata = json.loads(MANIFEST.read_bytes())
    artifact, = metadata["artifacts"]
    if (metadata["root"] != "../.." or metadata["release_type"] != "linux" or metadata["symbols"] != []
            or artifact["path"] != BUNDLE.as_posix() or metadata["supplement"]["path"] != SUPPLEMENT.as_posix()
            or metadata["flutter_version"] != os.environ["FLUTTER_VERSION"]):
        raise ValueError("Unexpected Linux registration inputs")
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for path in (MANIFEST, SUPPLEMENT, *SUPPLEMENT.rglob("*")):
            if path.resolve(strict=True) != path.absolute() or not (path.is_dir() or path.is_file()):
                raise ValueError("Expected regular Linux registration inputs")
            archive.add(path, recursive=False)
    with output.open("xb") as stream:
        stream.write(cipher.encrypt(data.getvalue()))


def restore(cipher, sealed, tarball):
    # Authenticate the tarball and metadata before extracting either one.
    data = cipher.decrypt(sealed.read_bytes())
    root = sealed.parent / "linux-registration"
    root.mkdir(mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        archive.extractall(root, filter="data")
    with tarfile.open(tarball, mode="r:gz") as archive:
        archive.extractall(root, filter="data")
    destination = root / BUNDLE
    destination.parent.mkdir(parents=True)
    (root / "AppFlowy").rename(destination)
    flutter = json.loads((root / MANIFEST).read_bytes())["flutter_version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", flutter):
        raise ValueError("Invalid Flutter SDK version")
    with open(os.environ["GITHUB_ENV"], "a") as env:
        print("FLUTTER_VERSION=" + flutter, file=env)


if __name__ == "__main__":
    tarball = Path(os.environ["LINUX_TARBALL"])
    sealed = Path(os.environ["RUNNER_TEMP"]) / "linux-registration.fernet"
    try:
        cipher = handoff(tarball)
        if sys.argv[1:] == ["seal"]:
            seal(cipher, sealed)
        elif sys.argv[1:] == ["restore"]:
            restore(cipher, sealed, tarball)
        else:
            raise ValueError("Unknown operation")
    except (KeyError, ValueError, TypeError, OSError, InvalidToken, tarfile.TarError):
        raise SystemExit("::error::Failed to verify Linux registration inputs.") from None
