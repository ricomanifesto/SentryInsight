"""A publishing job ends red unless the release was proved live."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
STEP = "Require a release proved live"


def _workflow() -> dict:
    source = (ROOT / ".github/workflows/publish-production.yml").read_text()
    return yaml.load(source, Loader=yaml.BaseLoader)


def _steps() -> list[dict]:
    return _workflow()["jobs"]["publish"]["steps"]


def _run_check(outcome: str, tip_outcome: str) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    assert bash
    return subprocess.run(
        [bash, "-e", "-c", _steps()[-1]["run"]],
        env={"OUTCOME": outcome, "TIP_OUTCOME": tip_outcome},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("outcome", "tip_outcome", "live"),
    [
        # A publish reports its own outcome and the state it resumed first.
        ("serving", "alias-regressed", True),
        ("released", "none", True),
        ("disabled", "not-resumed", True),
        ("no-op", "serving", True),
        ("no-op", "pre-boundary", True),
        ("superseded", "serving", True),
        ("verification-failed", "serving", False),
        ("held", "verification-failed", False),
        ("no-op", "verification-failed", False),
        ("no-op", "failed-attested", False),
        ("no-op", "alias-regressed", False),
        ("superseded", "verification-failed", False),
        ("rejected", "serving", False),
        # A resume reports the current release under both names.
        ("serving", "serving", True),
        ("none", "none", True),
        ("pre-boundary", "pre-boundary", True),
        ("failed-attested", "failed-attested", True),
        ("verification-failed", "verification-failed", False),
        ("alias-regressed", "alias-regressed", False),
        # Rollback and resolve report no current release.
        ("serving", "", True),
        ("failed-attested", "", True),
        ("verification-failed", "", False),
        ("held", "", False),
        ("no-op", "", False),
        # A result this job does not know is never taken as success.
        ("", "", False),
        ("some-new-outcome", "serving", False),
    ],
)
def test_the_job_passes_only_when_the_release_is_proved_live(
    outcome: str, tip_outcome: str, live: bool
):
    result = _run_check(outcome, tip_outcome)
    assert result.returncode == (0 if live else 1), result.stdout + result.stderr
    assert ("::error::" in result.stdout) is not live


def test_the_check_always_follows_the_publisher_and_reads_its_result():
    publisher, check = _steps()[-2:]
    assert publisher["name"] == "Run publisher"
    assert check["name"] == STEP
    for step in (publisher, check):
        assert "if" not in step and "continue-on-error" not in step
    assert check["env"] == {
        "OUTCOME": f"${{{{ steps.{publisher['id']}.outputs.outcome }}}}",
        "TIP_OUTCOME": f"${{{{ steps.{publisher['id']}.outputs.tip_outcome }}}}",
    }


def test_the_publisher_writes_the_outputs_the_check_reads(tmp_path):
    """A real resume in a repository with no release yet, without a network."""
    site, remote, output = (
        tmp_path / name for name in ("site", "remote.git", "output")
    )
    shutil.copytree(ROOT / "publication", site / "publication")
    env = {
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GITHUB_OUTPUT": str(output),
    }
    for command in (
        ["git", "init", "-q", "--bare", str(remote)],
        ["git", "init", "-q", str(site)],
        ["git", "-C", str(site), "remote", "add", "origin", str(remote)],
        ["node", str(site / "publication/cli.js"), "resume"],
    ):
        subprocess.run(command, env=env, check=True, capture_output=True)
    written = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert written == {"outcome": "none", "tip_outcome": "none"}


def _run_publisher(
    directory: Path, invocation: str, results: list[str]
) -> subprocess.CompletedProcess[str]:
    """Run the real step with a stand-in publisher that reports these results."""
    (directory / ".venv/bin").mkdir(parents=True)
    (directory / ".venv/bin/activate").touch()
    (directory / "results").write_text("".join(f"{line}\n" for line in results))
    node = directory / "bin/node"
    node.parent.mkdir()
    node.write_text("""#!/bin/bash
echo "$2" >> calls
IFS=: read -r outcome tip <<< "$(sed -n "$(wc -l < calls | tr -d ' ')p" results)"
echo "outcome=$outcome" >> "$GITHUB_OUTPUT"
if [ -n "$tip" ]; then echo "tip_outcome=$tip" >> "$GITHUB_OUTPUT"; fi
""")
    node.chmod(0o755)
    bash = shutil.which("bash")
    assert bash
    return subprocess.run(
        [bash, "-e", "-c", _steps()[-2]["run"]],
        cwd=directory,
        env={
            "PATH": f"{node.parent}:{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(directory / "output"),
            "GITHUB_REPOSITORY": "example/site",
            "GH_TOKEN": "example",
            "INVOCATION": invocation,
            "SOURCE_SHA": "0" * 40,
            "RELEASE_KEY": "example",
            "REASON": "example",
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_publisher_step_runs_only_the_commands_it_offers(tmp_path):
    offered = _workflow()["on"]["workflow_dispatch"]["inputs"]["invocation"]
    assert offered["type"] == "choice"
    # Seeding the delivery history is a command of the program, not of the workflow.
    assert "seed" not in offered["options"]
    for command in [*offered["options"], "seed", "admit", ""]:
        directory = tmp_path / f"run-{command}"
        result = _run_publisher(directory, command, ["serving"])
        if command in offered["options"]:
            assert result.returncode == 0, result.stderr
            assert (directory / "calls").read_text().split() == [command]
        else:
            assert result.returncode != 0, command
            assert not (directory / "calls").exists(), command


@pytest.mark.parametrize(
    ("invocation", "results", "live"),
    [
        # A repeated rollback names no current state, so a resume reads it.
        ("rollback", ["no-op", "serving:serving"], True),
        ("rollback", ["no-op", "verification-failed:verification-failed"], False),
        ("rollback", ["no-op", "failed-attested:failed-attested"], False),
        ("rollback", ["no-op", "none:none"], False),
        (
            "publish",
            ["superseded:alias-regressed", "failed-attested:failed-attested"],
            False,
        ),
        # A repaired release first reports the fault, then its real state.
        ("resume", ["alias-regressed:alias-regressed", "serving:serving"], True),
        (
            "resume",
            [
                "alias-regressed:alias-regressed",
                "verification-failed:verification-failed",
            ],
            False,
        ),
        ("publish", ["superseded:alias-regressed", "serving:serving"], True),
        ("publish", ["no-op:alias-regressed", "serving:serving"], True),
        # A release that was held or not proved is never replaced by a later state.
        ("publish", ["held:alias-regressed"], False),
        ("publish", ["verification-failed:alias-regressed"], False),
        ("rollback", ["held"], False),
        # Every other result stands on its own.
        ("publish", ["serving:alias-regressed"], True),
        ("publish", ["no-op:serving"], True),
        ("publish", ["no-op:verification-failed"], False),
        ("rollback", ["serving"], True),
    ],
)
def test_the_publisher_step_reads_the_state_the_release_ended_in(
    tmp_path, invocation: str, results: list[str], live: bool
):
    result = _run_publisher(tmp_path, invocation, results)
    assert result.returncode == 0, result.stderr
    calls, output = tmp_path / "calls", tmp_path / "output"
    assert calls.read_text().split() == [invocation, "resume"][: len(results)]
    final = dict(line.split("=", 1) for line in output.read_text().splitlines())
    result = _run_check(final["outcome"], final.get("tip_outcome", ""))
    assert result.returncode == (0 if live else 1), result.stdout + result.stderr
