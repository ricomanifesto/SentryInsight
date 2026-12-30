import itertools
import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from conftest import shard_items

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_validation_and_generation_use_the_owner_reporting_identity_verifier():
    verifier = "contracts/reporting-identity-verifier-v1.py"
    for workflow_name in ("validate.yml", "generate-report.yml"):
        workflow = (REPO_ROOT / ".github" / "workflows" / workflow_name).read_text()
        assert "Fetch canonical reporting identity verifier" in workflow
        assert "Check reporting identity verifier drift" in workflow
        assert "Fetch canonical reporting identity contract" in workflow
        assert "Check reporting identity contract drift" in workflow
        assert f"python3 {verifier} fetch" not in workflow
        assert workflow.count(f"python3 {verifier} compare") == 2
        assert "--artifact verifier" in workflow
        assert "--artifact contract" in workflow
        assert workflow.index("Set up Python") < workflow.index(
            "Fetch canonical reporting identity verifier"
        )
        assert workflow.index(
            "Fetch canonical reporting identity verifier"
        ) < workflow.index("Check reporting identity verifier drift")
        assert workflow.index(
            "Fetch canonical reporting identity contract"
        ) < workflow.index("Check reporting identity contract drift")


def test_validation_and_generation_use_the_owner_portfolio_primitives_verifier():
    verifier = "contracts/portfolio_primitives_verifier_v4.py"
    contract = "contracts/portfolio-primitives-v4.json"
    expected_steps = (
        "Fetch canonical portfolio primitives verifier",
        "Check portfolio primitives verifier drift",
        "Fetch canonical portfolio primitives contract",
        "Check portfolio primitives contract drift",
        "Verify shared publication kit parity",
    )
    for workflow_name in ("validate.yml", "generate-report.yml"):
        workflow = (REPO_ROOT / ".github" / "workflows" / workflow_name).read_text()
        anchor = workflow.index("Check reporting identity contract drift")
        previous_index = anchor
        for step_name in expected_steps:
            assert step_name in workflow
            step_index = workflow.index(step_name)
            assert previous_index < step_index
            previous_index = step_index
        assert f"python3 {verifier} fetch" not in workflow
        assert workflow.count(f"python3 {verifier} compare") == 2
        assert workflow.count(f"python3 {verifier} verify-publication-kit") == 1
        assert workflow.count("python3 scripts/fetch_portfolio_primitives.py") == 2
        assert f"--local-artifact {verifier}" in workflow
        assert (
            '--canonical-artifact "$RUNNER_TEMP/portfolio-primitives-verifier-v4.py"'
            in workflow
        )
        assert f"--local-artifact {contract}" in workflow

    validation = (REPO_ROOT / "scripts" / "check.sh").read_text()
    assert f"{verifier} verify-publication-kit --repo-root ." in validation
    assert validation.index(
        "scripts/package_pages.py --output test-results/pages"
    ) < validation.index(f"{verifier} verify-publication-kit --repo-root .")


def test_generate_report_workflow_stages_canonical_site():
    workflow = (REPO_ROOT / ".github" / "workflows" / "generate-report.yml").read_text()

    assert (
        "git add -f index.md index.html current-findings.json llms.txt robots.txt sitemap.xml"
        in workflow
    )
    assert "git add -f reports/" in workflow
    assert "git add -f assets/site.css assets/report.js assets/vendor/" in workflow


def test_generate_report_workflow_skips_noop_report_pushes():
    workflow = (REPO_ROOT / ".github" / "workflows" / "generate-report.yml").read_text()

    assert "git diff --cached --quiet" in workflow
    assert 'echo "No report changes to commit"' in workflow


def test_pull_requests_run_the_full_local_validation_gate():
    workflow = (REPO_ROOT / ".github" / "workflows" / "validate.yml").read_text()

    assert "pull_request:" in workflow
    assert "scripts/check.sh" in workflow
    assert "test-results/screenshots" in workflow
    assert "id: report-evidence" in workflow
    assert "steps.report-evidence.outputs.artifact-url" in workflow
    assert "GITHUB_STEP_SUMMARY" in workflow


def test_pages_workflow_deploys_only_after_validation():
    workflow = (REPO_ROOT / ".github" / "workflows" / "deploy-pages.yml").read_text()

    assert 'workflows: ["Validate"]' in workflow


def test_pages_workflow_accepts_only_trusted_main_events():
    workflow = yaml.load(
        (REPO_ROOT / ".github" / "workflows" / "deploy-pages.yml").read_text(),
        Loader=yaml.BaseLoader,
    )

    # Validate is the only trigger, so nobody can start a deployment by hand.
    assert workflow["on"] == {
        "workflow_run": {
            "workflows": ["Validate"],
            "branches": ["main"],
            "types": ["completed"],
        }
    }
    # Pin the whole admission expression so an additional OR path cannot bypass
    # the source-repository, event or branch restrictions.
    condition = " ".join(workflow["jobs"]["deploy"]["if"].split())
    assert condition == (
        "github.event_name == 'workflow_run' && "
        "github.event.workflow_run.conclusion == 'success' && "
        "github.event.workflow_run.event == 'push' && "
        "github.event.workflow_run.head_branch == 'main' && "
        "github.ref == 'refs/heads/main' && "
        "github.event.workflow_run.head_sha == github.sha && "
        "github.event.workflow_run.head_repository.full_name == github.repository"
    )


@pytest.mark.parametrize(
    "workflow_name", ["validate", "generate-report", "publish-production"]
)
def test_browser_jobs_use_version_matched_immutable_official_runtime(workflow_name):
    workflow = (
        REPO_ROOT / ".github" / "workflows" / f"{workflow_name}.yml"
    ).read_text()
    package = json.loads((REPO_ROOT / "package.json").read_text())
    lock = json.loads((REPO_ROOT / "package-lock.json").read_text())
    version = package["devDependencies"]["@playwright/test"]
    for name in ("@playwright/test", "playwright", "playwright-core"):
        assert lock["packages"][f"node_modules/{name}"]["version"] == version
    # Verified official MCR OCI index for this exact Playwright release.
    digest = "dcc5531e97840b9b5e794f2814476b21571c5124a3fca2267d73041f56e7580e"
    assert (
        f"      image: mcr.microsoft.com/playwright:v{version}-noble@sha256:{digest}"
        in workflow
    )
    assert "    container:\n" in workflow
    assert "    defaults:\n      run:\n        shell: bash\n" in workflow
    container_settings = workflow.split("    container:\n", 1)[1].split(
        "    defaults:", 1
    )[0]
    assert "options:" not in container_settings
    assert "actions/setup-python@" in workflow
    assert "astral-sh/setup-uv@" in workflow
    assert "actions/setup-node@" in workflow
    smoke = (
        'node -e \'require("@playwright/test").chromium.launch()'
        ".then(browser => browser.close())"
        ".catch(error => { console.error(error); process.exit(1); })'"
    )
    assert smoke in workflow
    assert workflow.index("npm ci") < workflow.index(smoke)
    gate = (
        "scripts/check.sh browser"
        if workflow_name == "validate"
        else "bash scripts/local_validation.sh"
    )
    assert workflow.index(smoke) < workflow.index(gate)


def test_container_runtime_preserves_full_validation_and_publisher_bash_semantics():
    validation = (REPO_ROOT / "scripts" / "check.sh").read_text()
    for gate in (
        "set -euo pipefail",
        "uv sync --group dev --frozen",
        "uv run ruff check .",
        "uv run black --check .",
        "uv run ty check",
        "-m pytest tests -q -p no:cacheprovider",
        "scripts/validate_report.py index.md",
        "scripts/build_site.py --check",
        "scripts/package_pages.py",
        "npm ci",
        "npm run test:browser",
    ):
        assert gate in validation
    publisher = (
        REPO_ROOT / ".github" / "workflows" / "publish-production.yml"
    ).read_text()
    assert "source .venv/bin/activate" in publisher
    assert "uv sync --group dev --frozen" in publisher
    assert "if: github.event_name != 'workflow_run'" in publisher
    assert "node publication/cli.js" in publisher
    generation = (
        REPO_ROOT / ".github" / "workflows" / "generate-report.yml"
    ).read_text()
    assert "gh api" not in generation
    assert "urllib.request" in generation
    assert "if: steps.validated.outputs.passed != 'true'" in generation


def test_generate_report_workflow_wires_host_preflight_before_container_generation():
    raw = (REPO_ROOT / ".github" / "workflows" / "generate-report.yml").read_text()
    document = yaml.load(raw, Loader=yaml.BaseLoader)
    jobs = document["jobs"]

    preflight = jobs["preflight"]
    assert preflight["runs-on"] == "ubuntu-24.04"
    assert "container" not in preflight
    assert preflight["permissions"] == {"contents": "read"}
    assert preflight["outputs"] == {
        "should_run": "${{ steps.check.outputs.should_run }}",
        "reason": "${{ steps.check.outputs.reason }}",
    }
    checkout = next(
        step for step in preflight["steps"] if step.get("name") == "Checkout code"
    )
    assert checkout["with"]["persist-credentials"] == "false"
    # The skip compares the live release with this checkout, so it must be main's
    # current tip, not the commit that was main when the schedule fired.
    assert checkout["with"]["ref"] == (
        "${{ github.ref == 'refs/heads/main' && github.ref || github.sha }}"
    )
    node_setup = next(
        step for step in preflight["steps"] if step.get("name") == "Set up Node"
    )
    assert node_setup["with"]["node-version"] == "24"
    check = next(
        step
        for step in preflight["steps"]
        if step.get("name") == "Check scheduled backup preflight"
    )
    assert check["id"] == "check"
    assert "node scripts/check_schedule_preflight.mjs" in check["run"]
    assert "::add-mask::%s" in check["run"]

    generate = jobs["generate-report"]
    assert generate["needs"] == "preflight"
    assert generate["if"] == "needs.preflight.outputs.should_run == 'true'"
    assert "container" in generate

    resume = jobs["resume-publication"]
    assert resume["needs"] == ["preflight", "generate-report"]
    assert (
        resume["if"] == "always() && needs.generate-report.outputs.published != 'true'"
    )


def _validate_jobs():
    return yaml.load(
        (REPO_ROOT / ".github/workflows/validate.yml").read_text(),
        Loader=yaml.BaseLoader,
    )["jobs"]


def test_local_validation_runs_the_whole_gate(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    wrapper = scripts / "local_validation.sh"
    wrapper.write_bytes((REPO_ROOT / "scripts/local_validation.sh").read_bytes())
    # Without an argument, check.sh runs every part. Its result must come back.
    check = scripts / "check.sh"
    check.write_text(
        '#!/bin/sh\necho "arguments: $#" >> "$(dirname "$0")/calls"\nexit 7\n'
    )
    check.chmod(0o700)

    result = subprocess.run(["bash", str(wrapper)], cwd=tmp_path, check=False)

    assert (scripts / "calls").read_text() == "arguments: 0\n"
    assert result.returncode == 7


def _shell_function(script: str, name: str) -> str:
    return script.split(f"\n{name}() {{\n", 1)[1].split("\n}\n", 1)[0]


def _script_part(script: str, name: str) -> list[str]:
    body = script.split(f"\n  {name})\n", 1)[1].split(";;", 1)[0]
    return [line.strip() for line in body.splitlines() if line.strip()]


CI_PARTS = {
    "static": ["install_python", "python_static", "site_checks", "node_checks"],
    "timed-tests": ["install_python", "prepare_tokenizer", "timed_tests"],
    "tests": [
        "install_python",
        "prepare_tokenizer",
        'parallel_tests "${1:?Name a share of the tests, such as 1/3}"',
    ],
    "coverage": [
        "install_python",
        'uv run coverage combine "${@:?Name the coverage files to combine}"',
        "uv run coverage report",
    ],
    "browser": ["install_python", "package_site", "browser_tests"],
}


def test_validation_jobs_run_every_part_of_the_gate_and_audit_the_lockfile():
    jobs = _validate_jobs()
    runs = [
        step["run"] for job in jobs.values() for step in job["steps"] if "run" in step
    ]
    assert [run for run in runs if "check.sh" in run] == [
        "scripts/check.sh browser",
        "scripts/check.sh static",
        "scripts/check.sh timed-tests",
        'scripts/check.sh tests "${{ matrix.shard }}/${{ strategy.job-total }}"',
        'scripts/check.sh coverage "$RUNNER_TEMP"/coverage/coverage-*',
    ]
    assert "npm audit --audit-level=high" in runs
    # The share count comes from the matrix, so the shares always cover the suite.
    shards = jobs["tests"]["strategy"]["matrix"]
    assert list(shards) == ["shard"]
    assert [int(shard) for shard in shards["shard"]] == list(
        range(1, len(shards["shard"]) + 1)
    )

    wrapper = (REPO_ROOT / "scripts/local_validation.sh").read_text()
    assert 'exec "$(dirname "$0")/check.sh"' in wrapper
    validation = (REPO_ROOT / "scripts/check.sh").read_text()
    assert _script_part(validation, "all") == [
        "install_python",
        "python_static",
        "prepare_tokenizer",
        "timed_tests",
        "parallel_tests",
        "site_checks",
        "node_checks",
        "browser_tests",
    ]
    # Together the CI parts run the same checks. The browser part packages the
    # site by itself, because site_checks does that on another runner.
    assert {name: _script_part(validation, name) for name in CI_PARTS} == CI_PARTS
    settings = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    assert settings["tool"]["coverage"]["report"]["fail_under"] == 80
    assert "uv lock --check" in _shell_function(validation, "install_python")
    assert "uv run mypy" in _shell_function(validation, "python_static")
    node = _shell_function(validation, "node_checks")
    assert "node_modules/.bin/eslint" in node
    assert "node_modules/.bin/tsc" in node
    assert "npm test" in node
    assert "npm run test:browser" in _shell_function(validation, "browser_tests")

    # The two runs together select every test. Parallel workers do not inherit
    # the interpreter's warning option, so each run also passes it to pytest.
    timed = _shell_function(validation, "timed_tests")
    parallel = _shell_function(validation, "parallel_tests")
    assert validation.count("-m pytest ") == 2
    for command in (timed, parallel):
        assert "-m pytest tests " in command
        assert "--cov=src" in command
        assert command.count("-W error") == 2
    assert "-m wall_clock " in timed and "-n " not in timed
    assert '-m "not wall_clock"' in parallel and "-n auto" in parallel
    # Only a share of the suite may record coverage without applying the limit.
    whole, share = parallel.split("if [[ $# -gt 0 ]]; then", 1)
    assert "coverage=(--cov-append)" in whole and "fail-under" not in whole
    assert '--cov-fail-under=0 --shard "$1"' in share


def test_validation_passes_only_when_every_job_succeeds():
    jobs = _validate_jobs()
    gate = jobs["validate"]
    assert set(gate["needs"]) == set(jobs) - {"validate"}
    assert gate["if"] == "always()"
    require, *later = gate["steps"]
    assert require["env"]["RESULTS"] == "${{ join(needs.*.result, ' ') }}"
    for results, passes in (
        ("success success success", True),
        ("success failure success", False),
        ("success success cancelled", False),
        ("skipped success success", False),
    ):
        completed = subprocess.run(
            ["bash", "-e", "-c", require["run"]],
            env={"PATH": os.environ["PATH"], "RESULTS": results},
            capture_output=True,
        )
        assert (completed.returncode == 0) is passes, results
    assert any("check.sh coverage" in step.get("run", "") for step in later)
    for name, job in jobs.items():
        assert "continue-on-error" not in job, name
        assert name == "validate" or "if" not in job
        for step in job["steps"]:
            assert "continue-on-error" not in step, (name, step)
            evidence = "report" in step["name"] and name == "browser"
            assert "if" not in step or evidence, (name, step["name"])


def test_shards_select_every_test_once():
    items = [f"test_{number}" for number in range(11)]
    shards = [shard_items(items, f"{index}/3") for index in (1, 2, 3)]
    assert sorted(itertools.chain(*shards)) == sorted(items)
    assert max(map(len, shards)) - min(map(len, shards)) <= 1
    for outside in ("0/3", "4/3"):
        with pytest.raises(pytest.UsageError):
            shard_items(items, outside)


def test_pages_checks_out_only_the_exact_trusted_main_revision():
    deploy = yaml.load(
        (REPO_ROOT / ".github/workflows/deploy-pages.yml").read_text(),
        Loader=yaml.BaseLoader,
    )["jobs"]["deploy"]
    assert deploy["steps"][0]["with"]["ref"] == "${{ github.sha }}"


def test_all_runner_jobs_have_bounded_runtime():
    for path in (REPO_ROOT / ".github/workflows").glob("*.yml"):
        workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        for name, job in workflow["jobs"].items():
            if "steps" in job:
                assert 0 < int(job.get("timeout-minutes", 0)) <= 180, (path, name)
