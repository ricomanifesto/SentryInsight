"""Workflow Lint may be skipped only when none of its inputs changed."""

import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_workflow_lint_runs_for_every_file_it_reads():
    lint = yaml.load(
        (REPO_ROOT / ".github" / "workflows" / "workflow-lint.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    triggers = lint["on"]
    # Everything under .github covers the workflows, the pinned linter version
    # and actionlint.yaml. The other two cover the metadata of local actions.
    inputs = [".github/**", "**/action.yml", "**/action.yaml"]
    assert triggers["pull_request"] == {"paths": inputs}
    assert triggers["push"] == {"branches": ["main"], "paths": inputs}
    # A merge queue run and a manual rerun are never filtered.
    assert triggers["merge_group"] == ""
    assert triggers["workflow_dispatch"] == ""

    # Linting a script file as well would need its path in the filter.
    commands = [step["run"] for step in lint["jobs"]["workflows"]["steps"][1:]]
    assert commands[-1].split("\n")[:2] == [
        "command -v shellcheck",
        '"$RUNNER_TEMP/actionlint" -color',
    ]
    # actionlint also opens the files a local action names. They sit beside its
    # metadata, so a local action must stay under .github.
    tracked = subprocess.run(
        ["git", "ls-files", "--", "*action.yml", "*action.yaml"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    actions = [p for p in tracked if Path(p).name in {"action.yml", "action.yaml"}]
    assert [path for path in actions if not path.startswith(".github/")] == []


# A sourced file counts wherever a command can start, not only on its own line.
SOURCED = re.compile(
    r"""(?:^|[;&|({!'"`]|\b(?:if|elif|then|else|while|until|do)|run:)[ \t]*(?:source|\.)[ \t]+["']?([^\s;&|)"']+)""",
    re.M,
)


@pytest.mark.parametrize(
    "line",
    [
        "          source scripts/env.sh",
        "      - run: source scripts/env.sh",
        '        run: "source scripts/env.sh"',
        "          cd scripts && source scripts/env.sh",
        "          if true; then . scripts/env.sh; fi",
        "          if source scripts/env.sh; then",
        "          elif ! . scripts/env.sh; then",
        "          while source scripts/env.sh; do",
        "          until source scripts/env.sh; do",
        "          (. scripts/env.sh)",
        '          source "scripts/env.sh"',
    ],
)
def test_sourced_files_are_found_wherever_a_command_starts(line):
    assert SOURCED.findall(line) == ["scripts/env.sh"]


def test_inline_shell_sources_no_tracked_file():
    # Inline ShellCheck follows sourced files, so a tracked one would be another
    # input. The virtual environment is untracked.
    for path in (REPO_ROOT / ".github" / "workflows").glob("*.y*ml"):
        assert set(SOURCED.findall(path.read_text())) <= {".venv/bin/activate"}, path
