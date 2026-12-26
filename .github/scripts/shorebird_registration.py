"""Bind each published platform's Shorebird release ID to one Builder run."""

import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_input import PLATFORMS, SOURCE, VERSION, valid_build_number, valid_registration
from shorebird import app_id


def collect():
    env = os.environ
    app = app_id()
    source, version = env["RELEASE_SOURCE"], env["BUILD_VERSION"]
    android, run = env["BUILD_NUMBER"], env["GITHUB_RUN_ID"]
    if (not re.fullmatch(SOURCE, source) or not re.fullmatch(VERSION, version)
            or not valid_build_number(android) or not re.fullmatch(r"[1-9][0-9]*", run)):
        raise ValueError("Invalid Builder release identity")

    # Compare the outputs to the original selection. A missing registration
    # must not silently turn a multi-platform release into a partial one.
    targets = env["TARGETS"].split()
    provided = {platform for platform in PLATFORMS if env.get(platform.upper())}
    if not targets or len(targets) != len(provided) or set(targets) != provided:
        raise ValueError("Incomplete Shorebird registrations")
    # Internal and production builds share one App Store Connect app, which
    # accepts each build number of a version only once.
    ios = "1" if env["INTERNAL_BUILD"] == "1" else "2"
    builds = {"android": android, "ios": ios, "macos": version, "windows": "3", "linux": "4"}
    release_ids = {}
    for platform in targets:
        record = json.loads(env[platform.upper()])
        if not isinstance(record, dict):
            raise ValueError("Invalid platform registration")
        release_ids[platform] = record.pop("release_id")
        if record != {"platform": platform, "app_id": app, "source": source,
                      "version": f"{version}+{builds[platform]}"}:
            raise ValueError("Registration does not match the selected build")
    if not valid_registration(app, release_ids):
        raise ValueError("Invalid Shorebird release IDs")
    return {"builder_run": int(run), "source": source, "version": version,
            "internal_build": env["INTERNAL_BUILD"], "app_id": app, "release_ids": release_ids}


if __name__ == "__main__":
    try:
        registration = collect()
        with Path("registration.json").open("x", encoding="utf-8") as output:
            json.dump(registration, output, sort_keys=True)
    except (OSError, KeyError, ValueError, TypeError):
        raise SystemExit("::error::Could not verify all selected Shorebird registrations.") from None
