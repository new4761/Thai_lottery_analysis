import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest


WORKFLOW = Path(".github/workflows/deploy.yml").read_text(encoding="utf-8")
NOTIFY_JOB = WORKFLOW[WORKFLOW.index("\n  notify-deployment:\n"):]
STATUS_STEP, COMMENT_STEP = NOTIFY_JOB.split("      - name: ")[1:]
REQUIRED_JOBS = ("test-and-validate", "build-generator", "deploy-github-pages")


def _literal_block(step, key):
    """Return the dedented text of a `key: |` block that ends its step."""
    return textwrap.dedent(step.split(f"{key}: |\n", 1)[1])


def _step_env(step, context):
    """Resolve the step's `NAME: ${{ expression }}` lines; unknown expressions raise KeyError."""
    return {
        name: context[expression]
        for name, expression in re.findall(r"^ +([A-Z_]+): \$\{\{ (\S+) \}\}$", step, re.M)
    }


def _run_status_step(results):
    """Run the real status script for the given job results; return (log, step outputs)."""
    context = {f"needs.{job}.result": result for job, result in zip(REQUIRED_JOBS, results)}
    with tempfile.TemporaryDirectory() as tmp:
        output_file = Path(tmp) / "output"
        output_file.touch()
        completed = subprocess.run(
            ["bash", "-e", "-c", _literal_block(STATUS_STEP, "run")],
            env={
                "PATH": os.environ["PATH"],
                "GITHUB_OUTPUT": str(output_file),
                **_step_env(STATUS_STEP, context),
            },
            stdout=subprocess.PIPE,
            check=True,
        )
        outputs = dict(
            line.split("=", 1) for line in output_file.read_text(encoding="utf-8").splitlines()
        )
    return completed.stdout.decode("utf-8"), outputs


def _run_comment_step(outputs):
    """Run the real comment script in Node with a fake GitHub client; return the request."""
    context = {f"steps.status.outputs.{name}": value for name, value in outputs.items()}
    script = (
        "const context = {repo: {owner: 'o', repo: 'r'}, sha: 'abc'};"
        "const github = {request: async (route, args) =>"
        " console.log(JSON.stringify({route, ...args}))};"
        "(async () => {" + _literal_block(COMMENT_STEP, "script") + "})()"
    )
    completed = subprocess.run(
        ["node", "-e", script],
        env={"PATH": os.environ["PATH"], **_step_env(COMMENT_STEP, context)},
        stdout=subprocess.PIPE,
        check=True,
    )
    return json.loads(completed.stdout.decode("utf-8"))


# (tests, build, pages) results -> expected headline
SUCCESS_HEADLINE = "✅ Generator deployed to GitHub Pages"
FAILED = "❌ Generator deployment did not complete: a job failed"
CANCELLED = "⚠️ Generator deployment did not complete: a job was cancelled"
SKIPPED = "⏭️ Generator was not deployed: a required job did not run"
INCOMPLETE_RUNS = {
    ("failure", "skipped", "skipped"): FAILED,
    ("success", "failure", "skipped"): FAILED,
    ("success", "success", "failure"): FAILED,
    ("success", "cancelled", "skipped"): CANCELLED,
    ("success", "success", "skipped"): SKIPPED,
    ("skipped", "skipped", "skipped"): SKIPPED,
    ("", "", ""): SKIPPED,
}


class DeployWorkflowTests(unittest.TestCase):
    def test_commit_comment_uses_supported_github_request(self):
        self.assertIn("uses: actions/github-script@v9", WORKFLOW)
        self.assertIn(
            "github.request('POST /repos/{owner}/{repo}/commits/{commit_sha}/comments'",
            WORKFLOW,
        )

    def test_commit_comment_remains_push_only(self):
        self.assertIn("if: github.event_name == 'push'", WORKFLOW)

    def test_pages_deployment_is_unchanged(self):
        self.assertIn("uses: peaceiris/actions-gh-pages@v3", WORKFLOW)
        self.assertIn("destination_dir: tools/lottery/generator", WORKFLOW)

    def test_notification_always_runs_and_waits_for_every_required_job(self):
        self.assertIn("    if: always()\n", NOTIFY_JOB)
        self.assertIn(f"    needs: [{', '.join(REQUIRED_JOBS)}]\n", NOTIFY_JOB)

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_success_is_announced_only_when_every_job_succeeded(self):
        log, outputs = _run_status_step(("success", "success", "success"))
        self.assertEqual(outputs["headline"], SUCCESS_HEADLINE)
        self.assertIn(SUCCESS_HEADLINE, log)
        self.assertIn(outputs["view_url"], log)
        self.assertTrue(outputs["view_url"].startswith("https://new4761.github.io/"))

        for results, headline in INCOMPLETE_RUNS.items():
            with self.subTest(results=results):
                log, outputs = _run_status_step(results)
                self.assertEqual(outputs["headline"], headline)
                self.assertEqual(outputs["view_url"], "")
                self.assertIn(headline, log)
                self.assertNotIn("✅", log)
                self.assertNotIn("https://", log)
                tests, build, pages = (result or "unknown" for result in results)
                self.assertIn(f"Tests: {tests}, Build: {build}, GitHub Pages: {pages}", log)

    @unittest.skipUnless(shutil.which("bash") and shutil.which("node"), "needs bash and node")
    def test_commit_comment_matches_the_job_results(self):
        _, outputs = _run_status_step(("success", "success", "success"))
        request = _run_comment_step(outputs)
        self.assertEqual(request["commit_sha"], "abc")
        self.assertEqual(
            request["body"],
            f"{SUCCESS_HEADLINE}\n\n{outputs['results']}\n\n📱 View: {outputs['view_url']}",
        )

        for results, headline in INCOMPLETE_RUNS.items():
            with self.subTest(results=results):
                _, outputs = _run_status_step(results)
                body = _run_comment_step(outputs)["body"]
                self.assertEqual(body, f"{headline}\n\n{outputs['results']}")


if __name__ == "__main__":
    unittest.main()
