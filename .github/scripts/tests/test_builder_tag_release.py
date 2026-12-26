"""Run the steps that offer and create the next Builder tag. gh is a stand-in."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import yaml


WORKFLOWS = Path(__file__).resolve().parents[2] / "workflows"
REPO = "repos/AppFlowy-IO/AppFlowy-Builder"
PAGE = "https://github.com/AppFlowy-IO/AppFlowy-Builder"
SHA = "a" * 40
GH = """
import json, os, sys
with open(os.environ["CALLS"], "a") as calls:
    calls.write(json.dumps([os.environ["GH_TOKEN"], *sys.argv[1:]]) + "\\n")
path = sys.argv[2]
answers = json.loads(os.environ["ANSWERS"])
kind = next((kind for kind in answers if f"/{kind}" in path), None)
if kind is None:
    sys.exit("gh: Not Found (HTTP 404)")
print(answers[kind])
"""


class BuilderTagWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.safe_load((WORKFLOWS / "builder_tag.yml").read_text())
        self.jobs = self.workflow["jobs"]

    def run_step(self, job, answers, **env):
        """Return the finished step, its outputs, its summary and its calls."""
        step, = self.jobs[job]["steps"]
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            (temp / "gh").write_text(f"#!{sys.executable} -I\n{GH}")
            (temp / "gh").chmod(0o755)
            files = {name: temp / name for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "CALLS")}
            for file in files.values():
                file.touch()
            result = subprocess.run(
                ["bash", "-e", "-c", step["run"]], capture_output=True, text=True,
                env=dict(PATH=f"{temp}:{os.environ['PATH']}", GITHUB_REPOSITORY="AppFlowy-IO/AppFlowy-Builder",
                         GITHUB_SERVER_URL="https://github.com", GITHUB_SHA=SHA, ANSWERS=json.dumps(answers),
                         **{name: str(file) for name, file in files.items()}, **env))
            return result, *(files[name].read_text() for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")), [
                json.loads(line) for line in files["CALLS"].read_text().splitlines()]

    def compare(self, tags, status=None):
        answers = {"git/matching-refs/tags/builder-v": "\n".join(f"refs/tags/builder-v{tag}" for tag in tags)}
        if status:
            answers["compare/"] = status
        return self.run_step("compare", answers, GH_TOKEN="job")

    def create(self, answers, token="admin"):
        return self.run_step("create", answers, GH_TOKEN=token, TAG="builder-v8")

    def test_only_the_approved_job_gets_the_token(self):
        self.assertEqual(self.workflow[True], {"push": {"branches": ["main"]}, "workflow_dispatch": None})
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        self.assertEqual(set(self.jobs), {"compare", "create"})
        compare, create = self.jobs["compare"], self.jobs["create"]
        self.assertEqual(compare["if"], "github.ref == 'refs/heads/main'")
        self.assertNotIn("environment", compare)
        self.assertNotIn("permissions", compare)
        step, = compare["steps"]
        self.assertEqual((compare["outputs"], step["id"], step["env"]), (
            {"tag": "${{ steps.next.outputs.tag }}"}, "next", {"GH_TOKEN": "${{ github.token }}"}))
        # Without a condition of its own this job stays out when the comparison stops.
        self.assertEqual((create["needs"], create["environment"], create["permissions"]),
                         ("compare", "builder-tag", {}))
        self.assertNotIn("if", create)
        # A step that runs other code could read the token.
        for job in (compare, create):
            self.assertEqual([step for step in job["steps"] if "uses" in step], [])
        self.assertEqual(create["steps"][0]["env"], {"GH_TOKEN": "${{ secrets.BUILDER_TAG_TOKEN }}",
                                                     "TAG": "${{ needs.compare.outputs.tag }}"})
        for path in WORKFLOWS.glob("*.y*ml"):
            with self.subTest(workflow=path.name):
                own = path.name == "builder_tag.yml"
                self.assertEqual(path.read_text().count("secrets.BUILDER_TAG_TOKEN"), int(own))
                self.assertEqual("environment: builder-tag" in path.read_text(), own)
                # The tag rule lets every token of an admin pass, so no workflow may need another one.
                self.assertLessEqual(set(re.findall(r"secrets\.(\w*TOKEN)\b", path.read_text())), {
                    "BUILDER_TAG_TOKEN", "GITHUB_TOKEN", "SENTRY_TOKEN", "SHOREBIRD_TOKEN", "SHOREBIRD_MANAGE_TOKEN"})

    def test_newer_commit_replaces_one_that_waits_for_approval(self):
        # Separate groups keep a run of another branch from cancelling the one of main.
        self.assertEqual(self.workflow["concurrency"],
                         {"group": "builder-tag-${{ github.ref }}", "cancel-in-progress": True})

    def test_first_tag_shows_the_code(self):
        for tags in ([], ["next", "0", "-1"]):
            with self.subTest(tags=tags):
                result, output, summary, calls = self.compare(tags)
                self.assertEqual((result.returncode, output), (0, "tag=builder-v1\n"), result.stderr)
                self.assertIn(f"### builder-v1 for commit {SHA[:10]}\n", summary)
                self.assertIn(f"Check [the code]({PAGE}/tree/{SHA}).", summary)
                self.assertEqual([call[:3] for call in calls],
                                 [["job", "api", f"{REPO}/git/matching-refs/tags/builder-v"]])

    def test_next_number_follows_the_highest_one(self):
        # Sorted as text, 9 would come after 10. Premium ignores the other names too.
        tags = ["9", "10", "2", "011", "12-test", "13.1", "x14", "15/16"]
        result, output, summary, calls = self.compare(tags, "ahead")
        self.assertEqual((result.returncode, output), (0, "tag=builder-v11\n"), result.stderr)
        self.assertEqual(calls[1][:3], ["job", "api", f"{REPO}/compare/refs/tags/builder-v10...{SHA}?per_page=1"])
        self.assertIn(f"Check [the changes since builder-v10]({PAGE}/compare/refs/tags/builder-v10...{SHA}).", summary)
        self.assertIn("approve `builder-tag`.\nEvery new Premium run then starts from builder-v11.", summary)

    def test_nothing_is_offered_without_a_newer_commit(self):
        for status in ("identical", "behind", "diverged"):
            with self.subTest(status=status):
                result, output, summary, _ = self.compare(["7"], status)
                self.assertEqual((result.returncode, output, summary), (1, "", ""))
                self.assertEqual(result.stdout, "::error::Only a commit after builder-v7 can get the next tag. "
                                                f"This one is {status}.\n")

    def test_failed_lookup_is_not_the_first_tag(self):
        for answers in ({}, {"git/matching-refs/tags/builder-v": "refs/tags/builder-v7"}):
            with self.subTest(answers=answers):
                result, output, summary, _ = self.run_step("compare", answers, GH_TOKEN="job")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual((output, summary), ("", ""))
                self.assertIn("HTTP 404", result.stderr)

    def test_approval_tags_exactly_the_shown_commit(self):
        result, _, summary, calls = self.create({"git/refs": ""})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [["admin", "api", f"{REPO}/git/refs", "-f", "ref=refs/tags/builder-v8",
                                  "-f", f"sha={SHA}", "--silent"]])
        self.assertEqual(summary, "Created builder-v8. Premium uses the highest number.\n")

    def test_missing_or_refused_token_is_explained(self):
        for answers, token, message, called in (
                ({"git/refs": ""}, "", "has no BUILDER_TAG_TOKEN. See Builder tags in the README.", False),
                ({}, "expired", "GitHub refused to create builder-v8.", True)):
            with self.subTest(token=token):
                result, _, summary, calls = self.create(answers, token)
                self.assertEqual((result.returncode, summary, bool(calls)), (1, "", called))
                self.assertTrue(result.stdout.startswith("::error::"), result.stdout)
                self.assertIn(message, result.stdout)
        readme = (WORKFLOWS.parents[1] / "README.md").read_text().splitlines()
        self.assertTrue({"## Builder tags", "### Builder tags"} & set(readme), "The README has no such section")


if __name__ == "__main__":
    unittest.main()
