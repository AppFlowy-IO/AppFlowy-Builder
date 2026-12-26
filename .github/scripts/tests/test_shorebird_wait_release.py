"""Check that no platform registers with Shorebird before every selected one is ready."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

GITHUB = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(GITHUB / "scripts"))
import shorebird_wait


JOBS = shorebird_wait.JOBS
WAIT = shorebird_wait.STEP
# Like the real command, this prints one JSON document per page without --slurp.
GH = '''
import json, os, sys
args = sys.argv[1:]
assert args[:2] == ["api", "--paginate"] and os.environ["GH_TOKEN"] == "fixture"
assert args[-1] == "repos/org/Builder/actions/runs/123/jobs?per_page=100"
print("sensitive", file=sys.stderr)
pages = json.loads(os.environ["PAGES"])
print(json.dumps(pages) if "--slurp" in args else "".join(map(json.dumps, pages)))
'''


def load(name):
    return yaml.safe_load((GITHUB / "workflows" / name).read_text())


def last_job(platform):
    """Return the job that registers this platform."""
    jobs = load(f"{platform}.yaml")["jobs"]
    return next((name, job) for name, job in jobs.items()
                if any(step.get("id") == "register" for step in job["steps"]))


def job(platform, status="in_progress", conclusion=None, result=None):
    steps = [dict(name="Check release payload", status="completed", conclusion="success"),
             dict(name=WAIT, status=status, conclusion=conclusion)]
    return dict(name=JOBS[platform], conclusion=result, steps=steps)


class RegistrationOrder(unittest.TestCase):
    def test_every_platform_waits_and_registers_after_everything_else(self):
        for platform in JOBS:
            with self.subTest(platform=platform):
                _, last = last_job(platform)
                *others, wait, register = last["steps"]
                self.assertEqual((wait["name"], register["id"]), (WAIT, "register"))
                self.assertFalse([step for step in others if step.get("name") == WAIT])
                self.assertEqual(register["working-directory"], "${{ runner.temp }}/linux-registration"
                                 if platform == "linux" else "frontend/appflowy_flutter")
                self.assertEqual(wait["env"], {"GH_TOKEN": "${{ github.token }}", "TARGETS": "${{ inputs.targets }}"})
                self.assertNotIn("continue-on-error", str(wait) + str(last.get("continue-on-error", "")))
                if platform == "linux":
                    # The whole job runs only for a release.
                    self.assertIn("inputs.shorebird == 'release'", last["if"])
                    self.assertNotIn("if", wait)
                else:
                    self.assertEqual(wait["if"], register["if"])
                    self.assertRegex(wait["if"], r"^(inputs\.shorebird|env\.SHOREBIRD_MODE) == 'release'$")

    def test_every_waiting_job_may_read_the_jobs_of_its_run(self):
        callers = load("release.yml")["jobs"]
        for platform in JOBS:
            with self.subTest(platform=platform):
                granted = callers["build-" + platform]["permissions"]
                self.assertEqual(granted["actions"], "read")
                # A job that names its own permissions keeps only those.
                self.assertEqual(last_job(platform)[1].get("permissions", granted)["actions"], "read")

    def test_job_names_match_the_ones_github_reports(self):
        callers = load("release.yml")["jobs"]
        for platform, name in JOBS.items():
            job_id, last = last_job(platform)
            self.assertEqual(f"{callers['build-' + platform]['name']} / {last.get('name', job_id)}", name)

    def test_run_finds_every_platform_across_pages(self):
        ready = [job(platform) for platform in ("android", "ios")]
        rest = [dict(name="Prepare release", conclusion="success"), job("macos", "completed", "success", "success"),
                job("windows"), job("linux"), dict(name="Shorebird iOS", conclusion="skipped", steps=[])]
        with tempfile.TemporaryDirectory(prefix="Shorebird wait ") as temp:
            gh = Path(temp) / "gh"
            gh.write_text(f"#!{sys.executable} -I\n{GH}")
            gh.chmod(0o755)
            env = dict(os.environ, PATH=temp + os.pathsep + os.environ["PATH"], GITHUB_WORKSPACE=str(GITHUB.parent),
                       GITHUB_REPOSITORY="org/Builder", GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1", GH_TOKEN="fixture",
                       TARGETS="android ios\nmacos windows  linux")
            failed = [dict(name="Build Linux / deb-install-test (arm64, 22.04)", conclusion="failure")]
            for platform in JOBS:
                _, last = last_job(platform)
                command = last["steps"][-2]["run"].replace("$env:GITHUB_WORKSPACE", "$GITHUB_WORKSPACE")
                for second, passes in ((rest, True), (failed, False)):
                    with self.subTest(platform=platform, passes=passes):
                        pages = json.dumps([dict(total_count=7, jobs=page) for page in (ready, second)])
                        result = subprocess.run(["bash", "-eo", "pipefail", "-c", command], cwd=GITHUB.parent,
                                                env=dict(env, PAGES=pages), capture_output=True, text=True, timeout=30)
                        self.assertEqual(result.returncode == 0, passes, result.stderr)
                        self.assertNotIn("sensitive", result.stdout + result.stderr)
                        self.assertEqual("this job registered nothing with Shorebird" in result.stderr, not passes)

    def read(self, answer, code=0):
        """Read one answer of the GitHub CLI: an error, raw bytes or pages."""
        def run(command, **options):
            if isinstance(answer, Exception):
                raise answer
            output = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
            result = subprocess.CompletedProcess(command, code, output)
            if options.get("check"):
                result.check_returncode()
            return result
        with patch.dict(os.environ, GITHUB_REPOSITORY="org/Builder", GITHUB_RUN_ID="123"), \
                patch.object(subprocess, "run", run):
            return shorebird_wait.progress()

    def test_only_a_running_or_passed_wait_step_counts_as_ready(self):
        for status, conclusion, ready in (("in_progress", None, True), ("completed", "success", True),
                                          ("completed", "failure", False), ("completed", "cancelled", False),
                                          ("completed", "skipped", False), ("queued", None, False),
                                          ("pending", None, False)):
            with self.subTest(status=status, conclusion=conclusion):
                failed, found = self.read([dict(jobs=[job("ios", status, conclusion)])])
                self.assertFalse(failed)
                self.assertEqual(found, {JOBS["ios"]} if ready else set())

    def test_a_repeated_linux_registration_finds_the_others_finished(self):
        # GitHub lists the finished jobs of the first attempt again, with their steps.
        jobs = [dict(job(platform, "completed", "success", "success"), run_attempt=2)
                for platform in JOBS if platform != "linux"]
        repeated = dict(job("linux"), run_attempt=2)
        self.assertEqual(self.read([dict(jobs=[*jobs, repeated])]), (False, set(JOBS.values())))
        # It cannot help if another platform failed as well.
        jobs[0]["conclusion"] = "failure"
        self.assertTrue(self.read([dict(jobs=[*jobs, repeated])])[0])

    def test_any_failed_job_stops_the_registration(self):
        for conclusion in ("failure", "cancelled", "timed_out"):
            with self.subTest(conclusion=conclusion):
                failed, _ = self.read([dict(jobs=[job("ios")]), dict(jobs=[dict(name="Any", conclusion=conclusion)])])
                self.assertTrue(failed)
        for conclusion in (None, "success", "skipped", "neutral"):
            self.assertFalse(self.read([dict(jobs=[dict(name="Any", conclusion=conclusion)])])[0])

    def test_unreadable_answers_count_as_not_yet(self):
        good = [dict(jobs=[job("ios")])]
        for answer, code in ((b"", 0), (b"<html>", 0), (b"{}{}", 0), ({}, 0), ([{}], 0), ([None], 0),
                             ([dict(jobs=None)], 0), ([dict(jobs=[dict(name="Any")])], 0),
                             ([dict(jobs=["ios"])], 0), (good, 1), (OSError(), 0),
                             (subprocess.TimeoutExpired("gh", 60), 0)):
            with self.subTest(answer=answer, code=code):
                self.assertEqual(self.read(answer, code), (False, set()))
        self.assertEqual(self.read(good), (False, {JOBS["ios"]}))

    def wait(self, targets, *answers, attempt="1"):
        """Follow scripted answers on a clock where each pause takes its full time."""
        clock = [0]

        def sleep(pause):
            clock[0] += pause
        output = io.StringIO()
        try:
            with patch.object(shorebird_wait, "progress", side_effect=answers), redirect_stdout(output), \
                    patch.object(shorebird_wait.time, "sleep", sleep), \
                    patch.object(shorebird_wait.time, "monotonic", lambda: clock[0]), \
                    patch.dict(os.environ, GITHUB_RUN_ATTEMPT=attempt):
                shorebird_wait.wait(targets)
        finally:
            self.waited, self.log = clock[0], output.getvalue()

    def test_waits_for_the_slowest_selected_platform(self):
        nobody, ios = (False, set()), (False, {JOBS["ios"]})
        both = (False, {JOBS["ios"], JOBS["linux"]})
        self.wait(["ios", "linux"], nobody, ios, nobody, ios, both)
        self.assertEqual(self.waited, 4 * 60)
        self.assertEqual(self.log.splitlines()[:2], ["Waiting for ios, linux.", "Waiting for linux."])
        self.wait(["ios"], ios)
        self.assertEqual(self.waited, 0)

    def test_failure_and_time_limit_say_nothing_was_registered(self):
        nobody, ios = (False, set()), (False, {JOBS["ios"]})
        advice = r"this job registered nothing with Shorebird\. Do not publish the draft.*start a new release"
        with self.assertRaisesRegex(SystemExit, "^::error::Another job of this release failed.*" + advice):
            self.wait(["ios", "linux"], ios, (True, {JOBS["ios"], JOBS["linux"]}))
        self.assertEqual(self.waited, 60)
        with self.assertRaisesRegex(SystemExit, "^::error::Still waiting for linux after 150 minutes.*" + advice):
            self.wait(["ios", "linux"], nobody, *[ios] * 150)
        self.assertEqual(self.waited, 150 * 60)

    def test_a_repeated_registration_points_to_the_earlier_attempt(self):
        # Only the Linux registration can be repeated, maybe after it got through.
        failed = (True, {JOBS["linux"]})
        with self.assertRaisesRegex(SystemExit, "registered nothing.*whether an earlier attempt did.*Do not publish"):
            self.wait(["linux"], failed, attempt="2")
        with self.assertRaises(SystemExit) as stopped:
            self.wait(["linux"], failed)
        self.assertNotIn("earlier attempt", str(stopped.exception))

    def test_unknown_selection_is_refused(self):
        script = str(GITHUB / "scripts/shorebird_wait.py")
        for targets in ("", " ", "ios web"):
            with self.subTest(targets=targets):
                result = subprocess.run([sys.executable, "-I", "-B", script], env=dict(os.environ, TARGETS=targets),
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 1)
                self.assertIn("::error::Expected the selected platforms", result.stderr)


if __name__ == "__main__":
    unittest.main()
