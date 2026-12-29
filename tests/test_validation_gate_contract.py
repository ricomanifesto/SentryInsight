import json
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_generate_report_workflow_checks_canonical_report_and_generated_site():
    workflow = (REPO_ROOT / ".github" / "workflows" / "generate-report.yml").read_text()

    assert "scripts/validate_report.py index.md" in workflow
    assert "scripts/build_site.py --check" in workflow
    assert "scripts/validate_report.py docs/index.md" not in workflow


def test_validation_and_generation_use_the_owner_reporting_identity_verifier():
    verifier = "contracts/reporting-identity-verifier-v1.py"
    for workflow_name in ("validate.yml", "generate-report.yml"):
        workflow = (REPO_ROOT / ".github" / "workflows" / workflow_name).read_text()
        assert "Fetch canonical reporting identity verifier" in workflow
        assert "Check reporting identity verifier drift" in workflow
        assert "Fetch canonical reporting identity contract" in workflow
        assert "Check reporting identity contract drift" in workflow
        assert workflow.count(f"python3 {verifier} fetch") == 2
        assert workflow.count(f"python3 {verifier} compare") == 2
        assert "--artifact verifier" in workflow
        assert "--artifact contract" in workflow
        assert "curl " not in workflow
        assert "cmp -s" not in workflow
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
        assert workflow.count(f"python3 {verifier} fetch") == 2
        assert workflow.count(f"python3 {verifier} compare") == 2
        assert workflow.count(f"python3 {verifier} verify-publication-kit") == 1
        assert workflow.count("python3 scripts/fetch_portfolio_primitives.py") == 2
        assert f"--local-artifact {verifier}" in workflow
        assert (
            '--canonical-artifact "$RUNNER_TEMP/portfolio-primitives-verifier-v4.py"'
            in workflow
        )
        assert f"--local-artifact {contract}" in workflow
        assert "portfolio-primitives-v1.json" not in workflow
        assert "portfolio-primitives-verifier-v1.py" not in workflow

    validation = (REPO_ROOT / "scripts" / "check.sh").read_text()
    assert f"{verifier} verify-publication-kit --repo-root ." in validation
    assert "portfolio-primitives-verifier-v1.py" not in validation
    assert validation.index(
        "scripts/package_pages.py --output test-results/pages"
    ) < validation.index(f"{verifier} verify-publication-kit --repo-root .")


def test_generate_report_workflow_stages_canonical_site_without_audio_or_docs():
    workflow = (REPO_ROOT / ".github" / "workflows" / "generate-report.yml").read_text()

    assert (
        "git add -f index.md index.html current-findings.json llms.txt robots.txt sitemap.xml"
        in workflow
    )
    assert "git add -f reports/" in workflow
    assert "git add -f assets/site.css assets/report.js assets/vendor/" in workflow
    assert "executive_summary.mp3" not in workflow
    assert "docs/" not in workflow
    assert "ELEVENLABS_API_KEY" not in workflow


def test_generate_report_workflow_skips_noop_report_pushes():
    workflow = (REPO_ROOT / ".github" / "workflows" / "generate-report.yml").read_text()

    assert "git diff --cached --quiet" in workflow
    assert 'echo "No report changes to commit"' in workflow
    assert "exit 0" in workflow
    assert 'git commit -m "Update exploitation report [automated]" ||' not in workflow


def test_generate_report_workflow_enforces_source_sha_gate_without_rebasing():
    document = yaml.load(
        (REPO_ROOT / ".github" / "workflows" / "generate-report.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    publish = next(
        step
        for step in document["jobs"]["generate-report"]["steps"]
        if step.get("name") == "Commit and push updated report"
    )
    script = publish["run"]

    assert "git pull --rebase" not in script
    assert "git rebase" not in script
    assert "git fetch origin main" in script
    assert "git rev-parse FETCH_HEAD" in script
    assert "git rev-parse HEAD^" in script
    assert "$GENERATION_SOURCE_SHA" in script
    assert "git push origin HEAD:main" in script
    assert "--force" not in script


def test_generate_report_workflow_serializes_provider_calls_and_publication():
    workflow = (REPO_ROOT / ".github" / "workflows" / "generate-report.yml").read_text()

    assert "concurrency:" in workflow
    assert "group: sentryinsight-report-generation" in workflow
    assert "cancel-in-progress: false" in workflow


def test_pull_requests_run_the_full_local_validation_gate():
    workflow = (REPO_ROOT / ".github" / "workflows" / "validate.yml").read_text()

    assert "pull_request:" in workflow
    assert "actions/setup-python@" in workflow
    assert "astral-sh/setup-uv@eb1897b8dc4b5d5bfe39a428a8f2304605e0983c" in workflow
    assert "actions/setup-node@" in workflow
    assert "npm ci" in workflow
    assert 'require("@playwright/test").chromium.launch()' in workflow
    assert "scripts/check.sh" in workflow
    assert (
        "actions/upload-artifact@b7c566a772e6b6bfb58ed0dc250532a479d7789f" in workflow
    )
    assert "test-results/screenshots" in workflow
    assert "id: report-evidence" in workflow
    assert "steps.report-evidence.outputs.artifact-url" in workflow
    assert "GITHUB_STEP_SUMMARY" in workflow
    assert "Rendered report review" in workflow


def test_generation_workflow_installs_the_locked_browser_runtime_before_validation():
    workflow = (REPO_ROOT / ".github" / "workflows" / "generate-report.yml").read_text()

    assert "actions/setup-node@" in workflow
    assert "cache: npm" in workflow
    assert "npm ci" in workflow
    assert 'require("@playwright/test").chromium.launch()' in workflow
    assert workflow.index(
        'require("@playwright/test").chromium.launch()'
    ) < workflow.index("bash scripts/local_validation.sh")
    generation_step = workflow.index("uv run python main.py")
    final_browser_step = workflow.rindex("npm run test:browser")
    assert generation_step < final_browser_step
    assert (
        "actions/upload-artifact@b7c566a772e6b6bfb58ed0dc250532a479d7789f" in workflow
    )
    assert "actions/upload-artifact@v4" not in workflow
    assert "astral-sh/setup-uv@v6" not in workflow
    assert "test-results/screenshots" in workflow
    assert "id: generated-report-evidence" in workflow
    assert "steps.generated-report-evidence.outputs.artifact-url" in workflow
    assert "GITHUB_STEP_SUMMARY" in workflow


def test_pages_workflow_deploys_only_a_packaged_artifact_after_validation():
    workflow = (REPO_ROOT / ".github" / "workflows" / "deploy-pages.yml").read_text()

    assert "workflow_run:" in workflow
    assert 'workflows: ["Validate"]' in workflow
    assert "github.event.workflow_run.conclusion == 'success'" in workflow
    assert "github.event.workflow_run.head_sha" in workflow
    assert "scripts/package_pages.py --output" in workflow
    assert "actions/configure-pages@" in workflow
    assert "actions/upload-pages-artifact@" in workflow
    assert "actions/deploy-pages@" in workflow
    assert "pages: write" in workflow
    assert "id-token: write" in workflow


def test_pages_workflow_accepts_only_trusted_main_events():
    workflow = yaml.load(
        (REPO_ROOT / ".github" / "workflows" / "deploy-pages.yml").read_text(),
        Loader=yaml.BaseLoader,
    )

    assert workflow["on"]["workflow_run"]["branches"] == ["main"]
    # Pin the whole admission expression so an additional OR path cannot bypass
    # the source-repository, event, branch or exact manual-commit restrictions.
    condition = " ".join(workflow["jobs"]["deploy"]["if"].split())
    assert condition == (
        "(github.event_name == 'workflow_dispatch' && "
        "github.ref == 'refs/heads/main' && "
        "(inputs.expected_commit == '' || inputs.expected_commit == github.sha)) || "
        "(github.event_name == 'workflow_run' && "
        "github.event.workflow_run.conclusion == 'success' && "
        "github.event.workflow_run.event == 'push' && "
        "github.event.workflow_run.head_branch == 'main' && "
        "github.ref == 'refs/heads/main' && "
        "github.event.workflow_run.head_sha == github.sha && "
        "github.event.workflow_run.head_repository.full_name == github.repository)"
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
    assert version == "1.62.1"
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
    assert "prepare_ubuntu_mirror" not in workflow
    assert "playwright install" not in workflow
    assert "apt-get" not in workflow
    assert "actions/setup-python@" in workflow
    assert "python-version: '3.11'" in workflow
    assert "astral-sh/setup-uv@" in workflow
    assert "actions/setup-node@" in workflow
    assert "node-version: '24'" in workflow
    smoke = (
        'node -e \'require("@playwright/test").chromium.launch()'
        ".then(browser => browser.close())"
        ".catch(error => { console.error(error); process.exit(1); })'"
    )
    assert smoke in workflow
    assert workflow.index("npm ci") < workflow.index(smoke)
    gate = (
        "scripts/check.sh"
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


def test_validation_uses_one_gate_and_audits_the_lockfile():
    workflow = yaml.load(
        (REPO_ROOT / ".github/workflows/validate.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    steps = workflow["jobs"]["validate"]["steps"]
    assert (
        next(s["run"] for s in steps if s["name"] == "Run validation")
        == "scripts/check.sh"
    )
    assert any(s.get("run") == "npm audit --audit-level=high" for s in steps)
    wrapper = (REPO_ROOT / "scripts/local_validation.sh").read_text()
    assert 'exec "$(dirname "$0")/check.sh"' in wrapper
    validation = (REPO_ROOT / "scripts/check.sh").read_text()
    assert "uv lock --check" in validation
    assert "uv run mypy" in validation
    assert "node_modules/.bin/eslint" in validation
    assert "node_modules/.bin/tsc" in validation
    assert "npm test" in validation
    assert "--cov=src" in validation
    # The two runs together select every test. Parallel workers do not inherit
    # the interpreter's warning option, so each run also passes it to pytest.
    commands = validation.replace("\\\n", "").split("-m pytest tests ")[1:]
    timed, parallel = (command.split("\n", 1)[0] for command in commands)
    assert "-W error" in timed and "-m wall_clock " in timed
    assert "-W error" in parallel and '-m "not wall_clock"' in parallel
    assert "-n auto" in parallel and "-n " not in timed
    assert "--cov-append" in parallel and "--cov-fail-under" not in parallel


def test_pages_checks_out_only_the_exact_trusted_main_revision():
    deploy = yaml.load(
        (REPO_ROOT / ".github/workflows/deploy-pages.yml").read_text(),
        Loader=yaml.BaseLoader,
    )["jobs"]["deploy"]
    assert deploy["steps"][0]["with"]["ref"] == "${{ github.sha }}"
    assert "github.event.workflow_run.head_sha == github.sha" in deploy["if"]


def test_all_runner_jobs_have_bounded_runtime():
    for path in (REPO_ROOT / ".github/workflows").glob("*.yml"):
        workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        for name, job in workflow["jobs"].items():
            if "steps" in job:
                assert 0 < int(job.get("timeout-minutes", 0)) <= 180, (path, name)
