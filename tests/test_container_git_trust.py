"""Check that each job's Git trust is limited to its checkout."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "workflow_name", ["validate", "generate-report", "publish-production"]
)
def test_container_git_trust_is_inherited_and_limited_to_checkout(workflow_name):
    workflow = (ROOT / ".github/workflows" / f"{workflow_name}.yml").read_text()
    document = yaml.load(workflow, Loader=yaml.BaseLoader)
    container_jobs = {"publish-production": "publish", "validate": "browser"}
    job_name = container_jobs.get(workflow_name, workflow_name)
    job = document["jobs"][job_name]
    configured = job["env"]
    assert configured == {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": "${{ github.workspace }}",
    }
    assert "git rev-parse --verify HEAD\n          git status --porcelain" in workflow
    assert (
        workflow.index("uses: actions/checkout@")
        < workflow.index("git rev-parse --verify HEAD")
        < workflow.index("name: Set up Python")
    )
    assert "safe.directory '*'" not in workflow
    assert "git config --global" not in workflow.split("name: Set up Python", 1)[0]
