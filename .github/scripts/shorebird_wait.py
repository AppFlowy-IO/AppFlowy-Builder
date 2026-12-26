"""Hold a platform's Shorebird registration until every selected platform is ready for its own."""

import json
import os
import subprocess
import time

# Each platform runs this step right before it registers, after its own
# build, checks and draft uploads. Reaching it means the platform is ready.
STEP = "Wait for every selected platform"
JOBS = {
    "android": "Build Android / android-arm64",
    "ios": "Build iOS / ios-arm64",
    "macos": "Build macOS / macos-universal",
    "windows": "Build Windows / windows-x86_64",
    "linux": "Build Linux / register-linux",
}
LIMIT = 150 * 60
PAUSE = 60


def unregistered():
    """Speak only for this attempt, because the Linux registration can be repeated."""
    earlier = "" if os.environ["GITHUB_RUN_ATTEMPT"] == "1" else " Check there whether an earlier attempt did."
    return (f"this job registered nothing with Shorebird.{earlier} Do not publish the draft, because apps from an "
            "unregistered build can never receive a hotfix.")


def progress():
    """Return whether a job of this run failed and which jobs are ready."""
    env = os.environ
    path = f"repos/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}/jobs?per_page=100"
    try:
        # Without --slurp, several pages arrive as several JSON documents.
        result = subprocess.run(["gh", "api", "--paginate", "--slurp", path], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60, check=True)
        jobs = [job for page in json.loads(result.stdout) for job in page["jobs"]]
        failed = any(job["conclusion"] in ("failure", "cancelled", "timed_out") for job in jobs)
        ready = {job["name"] for job in jobs for step in job.get("steps") or () if step["name"] == STEP
                 and (step["status"] == "in_progress"
                      or step["status"] == "completed" and step["conclusion"] == "success")}
        return failed, ready
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        # One failed read says nothing about the release. Only the limit ends it.
        return False, set()


def wait(targets):
    deadline = time.monotonic() + LIMIT
    reported = None
    while True:
        failed, ready = progress()
        if failed:
            raise SystemExit(f"::error::Another job of this release failed, so {unregistered()} Fix the cause and "
                             "start a new release.")
        missing = ", ".join(platform for platform in targets if JOBS[platform] not in ready)
        if not missing:
            print("Every selected platform is ready.")
            return
        if time.monotonic() >= deadline:
            raise SystemExit(f"::error::Still waiting for {missing} after {LIMIT // 60} minutes, so {unregistered()} "
                             "Check those jobs and start a new release.")
        if missing != reported:
            print(f"Waiting for {missing}.", flush=True)
            reported = missing
        time.sleep(PAUSE)


if __name__ == "__main__":
    selected = os.environ["TARGETS"].split()
    if not selected or not set(selected) <= JOBS.keys():
        raise SystemExit("::error::Expected the selected platforms in TARGETS.")
    wait(selected)
