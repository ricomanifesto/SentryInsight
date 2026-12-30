"""A run held by an unresolved earlier generation fails and says why."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
JOBS = yaml.load(
    (ROOT / ".github/workflows/generate-report.yml").read_text(),
    Loader=yaml.BaseLoader,
)["jobs"]
STEPS = JOBS["generate-report"]["steps"]
ADMIT = next(i for i, step in enumerate(STEPS) if step.get("id") == "admission")
FREE_MODEL = "openrouter/nvidia/nemotron-3.5-super-vl:free"
RELEASE_EVENT = {
    "client_payload": {
        "schema": "sentrydigest-release/v1",
        "site": "SentryDigest",
        "release_key": "a" * 64,
        "release_ref": "b" * 40,
        "source_revision": "c" * 40,
        "payload_digest": "d" * 64,
        "digest_content_digest": "e" * 64,
        "feed_sha256": "f" * 64,
        "news_data_sha256": "0" * 64,
    }
}
GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}


class Site:
    """A checkout with a local remote that runs the job's own admission steps."""

    def __init__(self, root: Path):
        self.root = root
        self.repo = root / "repo"
        self.remote = root / "remote.git"
        self.repo.mkdir()
        self._run("git", "init", "-q", "--bare", str(self.remote))
        self._run("git", "init", "-q", "--initial-branch=main")
        self._run("git", "remote", "add", "origin", str(self.remote))
        for name in ("publication", "src", "scripts"):
            shutil.copytree(
                ROOT / name,
                self.repo / name,
                ignore=shutil.ignore_patterns("test", "__pycache__"),
            )
        self._run("git", "add", ".")
        self._run("git", "commit", "-q", "-m", "Fixture")
        self._run("git", "push", "-q", "origin", "HEAD:main")

    def _run(self, *argv: str, check: bool = True, **env: str):
        return subprocess.run(
            argv,
            cwd=self.repo,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(self.root),
                **GIT_ENV,
                **env,
            },
            capture_output=True,
            text=True,
            check=check,
        )

    def start_generation(self, run_id: str, outcome: str | None) -> None:
        """Admit and start one generation; no outcome means its runner was lost."""
        event = self.root / "empty-event.json"
        event.write_text("{}")
        cli = ("node", "publication/cli.js")
        owner = ("--key", f"run:{run_id}", "--run-id", run_id)
        self._run(
            *cli,
            "admit",
            *("--event-name", "schedule", "--event-path", str(event)),
            *("--run-id", run_id, "--run-attempt", "1"),
        )
        self._run(*cli, "invoked", *owner)
        if outcome:
            self._run(
                *cli, "complete", *owner, "--outcome", outcome, "--binding", "none"
            )

    def run_job(self, run_id: str, event_name: str = "schedule", fallback: str = ""):
        """Run the steps from admission on, up to the first that starts generation."""
        event = self.root / "event.json"
        event.write_text(
            json.dumps(RELEASE_EVENT if event_name == "repository_dispatch" else {})
        )
        files = {name: self.root / f"{run_id}-{name}" for name in ("output", "summary")}
        for path in files.values():
            path.write_text("")
        outputs: dict[str, str] = {}
        failed, ran, log = False, [], ""
        for step in STEPS[ADMIT:]:
            if not _runs(step, outputs, failed, event_name):
                continue
            ran.append(step["name"])
            if step["name"] == "Record generation start":
                break
            env = {"READMIT": "false", "PAID_VERIFICATION": "false"}
            for name in step.get("env", {}):
                env.setdefault(name, outputs.get(name.lower(), ""))
            env.update(
                SENTRYINSIGHT_ADMISSION_GITHUB_TOKEN="fixture-token",
                GENERATION_MODEL=FREE_MODEL,
                SENTRYINSIGHT_FALLBACK_MODEL=fallback,
                GITHUB_EVENT_NAME=event_name,
                GITHUB_EVENT_PATH=str(event),
                GITHUB_REPOSITORY="fixture/report",
                GITHUB_REF="refs/heads/main",
                GITHUB_RUN_ID=run_id,
                GITHUB_RUN_ATTEMPT="1",
                GITHUB_OUTPUT=str(files["output"]),
                GITHUB_STEP_SUMMARY=str(files["summary"]),
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="safe.directory",
                GIT_CONFIG_VALUE_0=str(self.repo),
            )
            result = self._run(
                *("bash", "--noprofile", "--norc", "-eo", "pipefail"),
                *("-c", step["run"]),
                check=False,
                **env,
            )
            failed = failed or result.returncode != 0
            log += result.stdout + result.stderr
            outputs.update(
                line.split("=", 1) for line in files["output"].read_text().splitlines()
            )
        return failed, ran, outputs, log, files["summary"].read_text()

    def records(self) -> list[dict]:
        shown = self._run(
            *("git", "--git-dir", str(self.remote)),
            *("show", "publication-admission:state.json"),
        )
        return json.loads(shown.stdout)["records"]


def _runs(step: dict, outputs: dict, failed: bool, event_name: str) -> bool:
    """Evaluate a step's condition when only admission has set any output."""
    condition = step.get("if", "success()")
    if not re.search(r"\b(always|success|failure|cancelled)\(\)", condition):
        condition = f"success() && ({condition})"

    def value(match: re.Match) -> str:
        name = match.group()
        if name.startswith("steps.admission.outputs."):
            return repr(outputs.get(name.rsplit(".", 1)[1], ""))
        known = {"github.event_name": event_name, "github.ref": "refs/heads/main"}
        # A step that has not run reports "skipped" and no outputs.
        return repr(known.get(name, "skipped" if name.endswith(".outcome") else ""))

    expression = re.sub(r"\b(?:steps|github|vars)\.[\w.-]+", value, condition)
    for source, target in (
        ("always()", "True"),
        ("success()", str(not failed)),
        ("&&", " and "),
        ("||", " or "),
    ):
        expression = expression.replace(source, target)
    return bool(eval(expression, {"__builtins__": {}}))


@pytest.fixture
def site(tmp_path):
    return Site(tmp_path)


@pytest.mark.parametrize(
    ("event_name", "outcome"),
    [
        ("schedule", "failed"),
        ("repository_dispatch", "failed"),
        ("workflow_dispatch", "cancelled"),
        ("schedule", None),
    ],
)
def test_held_run_fails_and_names_the_run_that_caused_the_hold(
    site, event_name, outcome
):
    site.start_generation("301", outcome)
    before = site.records()

    failed, ran, outputs, log, summary = site.run_job("302", event_name)

    assert outputs["decision"] == "uncertain"
    assert failed, "a held run must not end green"
    # Nothing after the report of the hold runs, not even an always() step.
    assert ran == [
        "Admit generation",
        "Fail a run held by an unresolved earlier generation",
    ]
    error = next(line for line in log.splitlines() if line.startswith("::error"))
    for text in (error, summary):
        assert "Run 301" in text
        assert "https://github.com/fixture/report/actions/runs/301" in text
    assert "`readmit` set to `true`" in summary
    assert "fixture-token" not in log + summary

    # Reporting the hold does not release it: the next run is held as well.
    after = site.records()
    assert after[: len(before)] == before
    assert [record["stage"] for record in after[len(before) :]] == ["skipped"]
    assert site.run_job("303")[2]["decision"] == "uncertain"


def test_held_run_fails_when_the_admission_log_cannot_be_read(site):
    site.start_generation("301", "failed")
    shutil.rmtree(site.remote)
    result = site._run(
        *("node", "scripts/report_generation_hold.mjs"),
        check=False,
        UNCERTAIN_KEY="digest:" + "a" * 40,
        GITHUB_REPOSITORY="fixture/report",
    )
    assert result.returncode == 1
    assert "::error title=Report generation is on hold::" in result.stdout
    assert "admission key digest:" + "a" * 40 in result.stdout


def test_run_with_nothing_to_do_stays_green(site):
    site.start_generation("301", "published")
    failed, ran, outputs, log, _ = site.run_job("301")
    assert outputs["decision"] == "skipped-duplicate"
    assert (failed, ran) == (False, ["Admit generation"])
    assert "::error" not in log


@pytest.mark.parametrize(
    ("earlier_outcome", "fallback"),
    # A plan that cannot send a paid request is never held.
    [("not-published", ""), ("failed", "off")],
)
def test_admitted_run_goes_on_to_generation(site, earlier_outcome, fallback):
    site.start_generation("301", earlier_outcome)
    failed, ran, outputs, log, _ = site.run_job("302", fallback=fallback)
    assert outputs["decision"] == "admitted"
    assert (failed, ran) == (False, ["Admit generation", "Record generation start"])
    assert "::error" not in log


def test_publisher_still_resumes_the_current_release_after_a_held_run():
    resume = JOBS["resume-publication"]
    assert resume["if"] == (
        "always() && needs.generate-report.outputs.published != 'true'"
    )
    assert "continue-on-error" not in JOBS["generate-report"]
    assert all("continue-on-error" not in step for step in STEPS)
