"""Check release paths before desktop packaging or mobile archive upload."""

import argparse
from pathlib import Path, PurePosixPath
import zipfile


# The final app uses shared libraries or statically linked code. Source files,
# compiler outputs and linker inputs have no role in the installed product.
PRIVATE_NAMES = {
    ".cargo", ".git", ".rustup", ".fingerprint", ".rustc_info.json", "cargo.lock",
    "cargo.toml", "cargo.toml.orig", "cargokit", "rust", "rust-lib", "rust-toolchain",
    "rust-toolchain.toml", ".env", "client-defines.json", "key.properties",
}
PRIVATE_SUFFIXES = (
    ".rs", ".rs.bk", ".rlib", ".rmeta", ".crate", ".a", ".dll.lib", ".pdb",
    ".dwarf", ".dsym", ".dwo", ".dwp", ".debug", ".p12", ".jks",
)


def check_name(name):
    path = PurePosixPath(name.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError("Invalid path in release payload")
    for part in path.parts:
        part = part.casefold().rstrip(" .")
        if part in PRIVATE_NAMES or part.endswith(PRIVATE_SUFFIXES):
            # A rejected item can contain a private project path.
            raise ValueError("Release includes source, debug or private build files")


def check_directory(root):
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Expected a standalone release directory")
    root = root.resolve()
    files = 0
    for entry in root.rglob("*"):
        check_name(entry.relative_to(root).as_posix())
        if entry.is_symlink():
            # Framework version links must resolve inside this same bundle.
            if entry.readlink().is_absolute() or not entry.resolve(strict=True).is_relative_to(root):
                raise ValueError("Release link leaves the application bundle")
        elif entry.is_file():
            files += 1
    if not files:
        raise ValueError("Empty release directory")


def check_archive(path):
    if path.is_symlink() or path.suffix.lower() not in {".ipa", ".apk", ".aab"}:
        raise ValueError("Expected a mobile release archive")
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        if not any(not entry.is_dir() for entry in entries):
            raise ValueError("Empty mobile release")
        for entry in entries:
            check_name(entry.filename)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--directory", type=Path)
    source.add_argument("--archive", type=Path, nargs="+")
    args = parser.parse_args()
    try:
        if args.directory:
            check_directory(args.directory)
        else:
            for archive in args.archive:
                check_archive(archive)
    except (RuntimeError, OSError, ValueError, zipfile.BadZipFile):
        raise SystemExit("Release payload rejected. Check the private build inputs and packaged files.") from None


if __name__ == "__main__":
    main()
