"""Move one reviewed patch between tracks, increase its rollout or roll it back."""

import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_input import VERSION, valid_build_number
from shorebird import LOOKUP_TIMEOUT, CommandFailed, app_id, flutter_warning, run_cli, single_result

# Different Flutter revisions cannot be registered under the same Shorebird
# release. Android uses the native version code and macOS retains Sparkle's
# increasing bundle version. Other platforms have fixed, distinct suffixes.
# iOS has one per audience: App Store Connect accepts each number only once.
def valid_release(platform, version, internal):
    name, _, build = version.partition("+")
    if not re.fullmatch(VERSION, name):
        return False
    if platform == "android":
        return valid_build_number(build)
    ios = "1" if internal else "2"
    return {"ios": ios, "macos": name, "windows": "3", "linux": "4"}.get(platform) == build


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
    release = run_cli("releases", "info", f"--app-id={app}", f"--release-version={version}",
                      timeout=LOOKUP_TIMEOUT).get("release")
    if (not isinstance(release, dict) or release.get("app_id") != app or release.get("version") != version
            or type(release.get("id")) is not int or str(release["id"]) != release_id
            or not isinstance(release.get("platforms"), dict) or platform not in release["platforms"]):
        raise SystemExit("Shorebird release does not match the staging registration. Check its identity in the console.")
    return release


def active_patches(app, version, platform, track):
    # Devices take the highest of these numbers. The CLI cannot filter the list
    # by platform. It has one row per patch, platform and track, and a patch
    # without a track has no channel.
    rows = run_cli("patches", "list", f"--app-id={app}", f"--release-version={version}").get("patches")
    if not isinstance(rows, list) or not all(
            isinstance(row, dict) and type(row.get("number")) is int and isinstance(row.get("platform"), str)
            and type(row.get("is_rolled_back")) is bool for row in rows):
        raise SystemExit("::error::Shorebird returned an unexpected patch list. Check this release's patches in the "
                         "console before promoting.")
    return [row["number"] for row in rows
            if row["platform"] == platform and row.get("channel") == track and not row["is_rolled_back"]]


def remaining(app, version, platform, track):
    # Withdrawing a patch brings back an older one that was never withdrawn,
    # even if it is just as faulty. The rollback itself is already confirmed.
    try:
        highest = max(active_patches(app, version, platform, track), default=None)
    except SystemExit:
        return "Check in the Shorebird console which patch devices get now."
    if highest is None:
        return f"No active patch is left on {track}, so devices return to the released app."
    return f"Patch {highest} is now the highest active patch on {track}. Withdraw it too if it has the same problem."


def manage():
    env = os.environ
    if not env.get("SHOREBIRD_TOKEN"):
        # GitHub creates a missing environment without any protection, so do not
        # suggest to only save the key.
        raise SystemExit("::error::Missing the key for track changes. Set up this repository's shorebird-production "
                         "environment with the secret SHOREBIRD_MANAGE_TOKEN as the README describes, then start a new "
                         "run.")
    operation, platform = env["OPERATION"], env["PLATFORM"]
    version, number = env["RELEASE_VERSION"], env["PATCH_NUMBER"]
    percent = env.get("PERCENTAGE", "")
    if (not valid_release(platform, version, env["INTERNAL_BUILD"] == "1")
            or not re.fullmatch(r"[1-9][0-9]{0,9}", number)):
        raise SystemExit("::error::Expected a release with its original build number (iOS uses 1 for internal and 2 for "
                         "production builds) and a positive patch number.")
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
        raise SystemExit("Use the exact registration from the staging summary and the internal_build setting of that "
                         "release.")
    release = verify_release(app, version, platform, release_id)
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
    if operation == "promote":
        # An older patch would be reported as live without reaching any device.
        newer = max(active_patches(app, version, platform, "stable"), default=0)
        if newer > int(number):
            raise SystemExit(f"::error::Patch {newer} is already on stable, and devices take the highest patch number. "
                             f"Roll back patch {newer} first, or promote a newer patch.")
        if warning := flutter_warning(release):
            print(warning, flush=True)

    try:
        result = run_cli("patches", operation, *target, *flags)
    except CommandFailed as error:
        if error.reason != "patch_approval_required":
            raise
        # Stay red, because nothing is live yet. Promoting again would only
        # replace the request, so name the operation that confirms it.
        raise SystemExit("::error::Not live yet. The stable track needs an approval, and this run requested it. After "
                         f"someone approves it in the Shorebird console, the patch goes live at {percent}%. Then run "
                         f"rollout with {percent} to confirm. Do not promote it again.") from None
    after = selected_patch(result, platform, number)
    confirmed = (result.get("track") == "stable" if operation == "promote"
                 else result.get("action") == operation)
    if (result.get("app_id") != app or result.get("release_version") != version
            or result.get("patch_number") != int(number) or type(result.get("changed")) is not bool
            or not confirmed or after["id"] != before["id"]):
        raise SystemExit("Unexpected Shorebird result. Check the patch in the console before retrying.")

    # The CLI constructs a successful mutation response from the requested
    # values. Read the state back to see what the server really did.
    try:
        verify_release(app, version, platform, release_id)
        live = selected_patch(run_cli("patches", "info", *target), platform, number)
    except CommandFailed:
        raise SystemExit("::error::Shorebird accepted the change, but it could not be confirmed. Check the patch in "
                         "the Shorebird console before retrying.") from None
    if (live["id"] != before["id"] or live["is_rolled_back"] != (operation == "rollback")
            or (operation != "rollback" and (live.get("channel") != "stable"
                                             or live.get("rollout_percentage") != float(percent)))):
        raise SystemExit("::error::Change unconfirmed. Check the patch in the Shorebird console before retrying.")

    outcome = "changed" if result["changed"] else "already applied"
    state = f"stable at {percent}%" if percent else "rolled back"
    message = f"Shorebird {operation} ({outcome}) for {platform} `{version}` patch {number} on `{app}` — {state}."
    if operation == "rollback":
        message += " " + remaining(app, version, platform, "staging" if env["INTERNAL_BUILD"] == "1" else "stable")
    with open(env["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(message, file=summary)


if __name__ == "__main__":
    manage()
