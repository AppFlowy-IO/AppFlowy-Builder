"""Move one reviewed patch between tracks, increase its rollout or roll it back."""

import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_input import VERSION, valid_build_number
from shorebird import app_id, run_cli, single_result

# Different Flutter revisions cannot be registered under the same Shorebird
# release. Android uses the native version code and macOS retains Sparkle's
# increasing bundle version. Other platforms have fixed, distinct suffixes.
def valid_release(platform, version):
    name, _, build = version.partition("+")
    if not re.fullmatch(VERSION, name):
        return False
    if platform == "android":
        return valid_build_number(build)
    return {"ios": "1", "macos": name, "windows": "3", "linux": "4"}.get(platform) == build


def selected_patch(data, platform, number):
    # A patch number can be shared across platforms. Fail closed if the CLI
    # did not honor the platform selection, even when the first row matches.
    patch = single_result(data, "patches")
    if (patch.get("platform") != platform or type(patch.get("number")) is not int or patch["number"] != int(number)
            or type(patch.get("id")) is not int or type(patch.get("is_rolled_back")) is not bool):
        raise SystemExit("Expected exactly one matching Shorebird patch. Check the release and platform.")
    return patch


def verify_release(app, version, platform, release_id):
    # CLI 1.6.162 omits the release ID from patches info. A deleted release
    # can be recreated at the same version with overlapping patch numbers.
    release = run_cli("releases", "info", f"--app-id={app}", f"--release-version={version}").get("release")
    if (not isinstance(release, dict) or release.get("app_id") != app or release.get("version") != version
            or type(release.get("id")) is not int or str(release["id"]) != release_id
            or not isinstance(release.get("platforms"), dict) or platform not in release["platforms"]):
        raise SystemExit("Shorebird release does not match the staging registration. Check its identity in the console.")


def manage():
    env = os.environ
    operation, platform = env["OPERATION"], env["PLATFORM"]
    version, number = env["RELEASE_VERSION"], env["PATCH_NUMBER"]
    percent = env.get("PERCENTAGE", "")
    if not valid_release(platform, version) or not re.fullmatch(r"[1-9][0-9]{0,9}", number):
        raise SystemExit("Expected a release with its original build number and a positive patch number.")
    if operation == "rollback":
        if percent:
            raise SystemExit("Leave the percentage empty for rollback.")
        flags = []
    elif operation in ("promote", "rollout") and env["INTERNAL_BUILD"] == "0":
        if not re.fullmatch(r"(0|[1-9][0-9]{0,2})(\.[0-9]{1,2})?", percent) or not 0 < float(percent) <= 100:
            raise SystemExit("Specify a percentage from 0.01 to 100 with up to two decimal places.")
        flags = ["--track=stable", f"--rollout={percent}"] if operation == "promote" else [f"--percentage={percent}"]
    else:
        raise SystemExit("Select a valid operation. Internal builds only support rollback.")

    app = app_id()
    registered_app, _, release_id = env.get("REGISTRATION", "").partition("/")
    if registered_app != app or not re.fullmatch("[1-9][0-9]*", release_id):
        raise SystemExit("Use the selected app's exact registration from the staging summary.")
    verify_release(app, version, platform, release_id)
    target = [f"--app-id={app}", f"--platforms={platform}", f"--release-version={version}", f"--patch-number={number}"]
    # Rollout raises the patch on its current track. Verify that track before
    # issuing the command so a staging patch cannot be mistaken for stable.
    before = selected_patch(run_cli("patches", "info", *target), platform, number)
    if operation != "rollback":
        expected = "staging" if operation == "promote" else "stable"
        if before["is_rolled_back"] or before.get("channel") != expected:
            raise SystemExit(f"Expected an active patch on {expected}. Check the patch before proceeding.")
        current = before.get("rollout_percentage", 100)
        if operation == "rollout" and (type(current) not in (int, float) or not 0 < current <= float(percent)):
            raise SystemExit("A rollout can only be increased. Use rollback to withdraw the patch.")

    result = run_cli("patches", operation, *target, *flags)
    after = selected_patch(result, platform, number)
    confirmed = (result.get("track") == "stable" if operation == "promote"
                 else result.get("action") == operation)
    if (result.get("app_id") != app or result.get("release_version") != version
            or result.get("patch_number") != int(number) or type(result.get("changed")) is not bool
            or not confirmed or after["id"] != before["id"]):
        raise SystemExit("Unexpected Shorebird result. Check the patch in the console before retrying.")

    # The CLI constructs a successful mutation response from the requested
    # values. A protected track can still be awaiting approval on the server.
    verify_release(app, version, platform, release_id)
    live = selected_patch(run_cli("patches", "info", *target), platform, number)
    if (live["id"] != before["id"] or live["is_rolled_back"] != (operation == "rollback")
            or (operation != "rollback" and (live.get("channel") != "stable"
                                             or live.get("rollout_percentage") != float(percent)))):
        raise SystemExit("Change unconfirmed. Check the patch and pending approvals in Shorebird before retrying.")

    outcome = "changed" if result["changed"] else "already applied"
    state = f"stable at {percent}%" if percent else "rolled back"
    with open(env["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(f"Shorebird {operation} ({outcome}) for {platform} `{version}` patch {number} on `{app}` — {state}.",
              file=summary)


if __name__ == "__main__":
    manage()
