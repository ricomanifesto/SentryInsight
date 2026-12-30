"""A weekly job warns once before the site reaches a size limit of its builder."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/check_size_headroom.py"
sys.path.insert(0, str(ROOT))

from scripts import check_size_headroom as headroom  # noqa: E402
from scripts.build_static_artifact import (  # noqa: E402
    DEFAULT_LIMITS,
    StaticArtifactError,
)
from tests import test_static_artifact  # noqa: E402

REPOSITORY = "owner/site"
BOT = "github-actions[bot]"
# The committed copy of this site that the builder tests use.
template = test_static_artifact.template
site = test_static_artifact.fixture
FAKE_GH = """#!{python}
import json, os, sys
with open(os.environ["GH_CALLS"], "a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1] == "api":
    if os.environ["GH_ISSUES"] == "unavailable":
        sys.exit("HTTP 502")
    print(os.environ["GH_ISSUES"])
elif os.environ["GH_CREATE_STATUS"] != "201":
    sys.exit("HTTP " + os.environ["GH_CREATE_STATUS"])
else:
    print("https://github.com/owner/site/issues/7")
"""


def _record(**used: int) -> dict:
    return {
        "revision": "a" * 40,
        "largest_file": "archive/index.html",
        "used": {**dict.fromkeys(DEFAULT_LIMITS, 1), **used},
        "limits": DEFAULT_LIMITS,
    }


def _issue(login: str = BOT, body: str | None = headroom.MARKER) -> dict:
    return {
        "user": {"login": login},
        "body": body,
        "html_url": "https://github.com/owner/site/issues/3",
    }


@pytest.fixture
def warn(tmp_path):
    """Run the real command against a stand-in for the GitHub CLI."""
    gh, calls = tmp_path / "gh", tmp_path / "calls"
    gh.write_text(FAKE_GH.format(python=sys.executable))
    gh.chmod(0o755)

    def run(record, issues: object = None, create_status: int = 201):
        path = tmp_path / "record.json"
        if record is not None:
            path.write_text(record if isinstance(record, str) else json.dumps(record))
        calls.write_text("")
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "warn", str(path)],
            env={
                "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
                "GH_CALLS": str(calls),
                "GH_ISSUES": (
                    issues if isinstance(issues, str) else json.dumps(issues or [[]])
                ),
                "GH_CREATE_STATUS": str(create_status),
                "GITHUB_REPOSITORY": REPOSITORY,
            },
            capture_output=True,
            text=True,
        )
        sent = [json.loads(line) for line in calls.read_text().splitlines()]
        return result, [call for call in sent if call[:2] == ["issue", "create"]]

    return run


@pytest.mark.parametrize("name", DEFAULT_LIMITS)
def test_an_issue_is_opened_from_three_quarters_of_any_limit(warn, name):
    threshold = DEFAULT_LIMITS[name] * 3 // 4
    for size, expected in ((threshold - 1, 0), (threshold, 1), (threshold + 1, 1)):
        result, created = warn(_record(**{name: size}))
        assert result.returncode == 0, result.stderr
        assert len(created) == expected, size
    over, created = warn(_record(**{name: DEFAULT_LIMITS[name] * 2}))
    assert over.returncode == 0 and len(created) == 1
    body = created[0][created[0].index("--body") + 1]
    assert (
        headroom.MARKER in body
        and "| 200% |" in body
        and "`archive/index.html`" in body
    )
    assert created[0][created[0].index("--repo") + 1] == REPOSITORY


def test_an_open_warning_stops_a_second_issue(warn):
    close = _record(max_total_bytes=DEFAULT_LIMITS["max_total_bytes"])
    # The open warning can be on a later page of the list.
    result, created = warn(close, [[_issue(body=None)], [_issue()]])
    assert result.returncode == 0, result.stderr
    assert created == []
    assert "issues/3" in result.stdout


@pytest.mark.parametrize(
    "other", [_issue(login="visitor"), _issue(body="Another report")]
)
def test_an_unrelated_issue_does_not_hide_the_warning(warn, other):
    close = _record(max_total_bytes=DEFAULT_LIMITS["max_total_bytes"])
    result, created = warn(close, [[other]])
    assert result.returncode == 0, result.stderr
    assert len(created) == 1


@pytest.mark.parametrize(
    "record",
    [
        None,
        "",
        "{}",
        {**_record(), "used": {}},
        {**_record(), "used": {}, "limits": {}},
        {**_record(), "used": {"max_total_bytes": 1}},
        {**_record(), "limits": {"max_total_bytes": 2}},
        _record(max_total_bytes=0),
        _record(max_total_bytes=None),
    ],
)
def test_a_missing_or_partial_measurement_fails(warn, record):
    result, created = warn(record)
    assert result.returncode != 0
    assert created == []


def test_an_unreadable_issue_list_fails_instead_of_opening_a_second_issue(warn):
    close = _record(max_total_bytes=DEFAULT_LIMITS["max_total_bytes"])
    result, created = warn(close, "unavailable")
    assert result.returncode != 0
    assert created == []


def test_a_warning_that_cannot_be_opened_fails(warn):
    result, created = warn(
        _record(max_total_bytes=DEFAULT_LIMITS["max_total_bytes"]), "[]", 403
    )
    assert len(created) == 1
    assert result.returncode != 0


def test_the_measurement_is_what_the_builder_publishes_against_its_limits(
    site, monkeypatch
):
    built = site.build()
    sizes = {
        path.relative_to(built.artifact_dir).as_posix(): path.stat().st_size
        for path in built.artifact_dir.rglob("*")
        if path.is_file()
    }
    editions = sum(
        size
        for path, size in sizes.items()
        # Only a retained edition has a time in its name.
        if path.startswith("reports/") and "T" in path
    )
    record = headroom.measure(site.source)
    assert record["revision"] == site.revision
    assert record["limits"] is DEFAULT_LIMITS
    assert record["used"] == {
        "max_file_bytes": max(sizes.values()),
        "max_total_bytes": sum(sizes.values()) - editions,
        "max_edition_bytes": editions,
    }
    assert sizes[record["largest_file"]] == max(sizes.values())

    # A site that is already over its limits is measured, not refused.
    for name in DEFAULT_LIMITS:
        monkeypatch.setitem(DEFAULT_LIMITS, name, 8)
    with pytest.raises(StaticArtifactError, match="ceiling"):
        site.build()
    assert headroom.measure(site.source)["used"] == record["used"]


def test_a_failed_build_is_not_a_measurement(site):
    (site.source / "index.md").unlink()
    site.commit("incomplete site", "index.md")
    with pytest.raises(StaticArtifactError, match="index.md is required"):
        headroom.measure(site.source)


def test_the_limits_stay_within_what_the_publisher_can_check():
    cli = (ROOT / "publication/src/cli.ts").read_text()
    git = (ROOT / "publication/src/git.ts").read_text()
    fetched = re.search(r"MAX_FETCH_BYTES = (\d+) \* 1024 \* 1024;", cli)
    buffered = re.search(r"maxBuffer: (\d+) \* 1024 \* 1024,", git)
    release = DEFAULT_LIMITS["max_total_bytes"] + DEFAULT_LIMITS["max_edition_bytes"]
    assert fetched and DEFAULT_LIMITS["max_file_bytes"] <= int(fetched[1]) << 20
    assert buffered and release < int(buffered[1]) << 20


def test_only_the_warning_step_can_write_issues():
    folder = ROOT / ".github/workflows"
    source = (folder / "site-size.yml").read_text()
    document = yaml.load(source, Loader=yaml.BaseLoader)
    assert document["permissions"] == {"contents": "read"}
    assert list(document["jobs"]) == ["headroom"]
    job = document["jobs"]["headroom"]
    assert job["permissions"] == {"contents": "read", "issues": "write"}
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert "env" not in document and "env" not in job
    *setup, measure, report = job["steps"]
    command = "uv run --frozen python -B scripts/check_size_headroom.py"
    path = '"$RUNNER_TEMP/site-size.json"'
    # An exact match also rules out a skipped step or an ignored failure, which
    # would look like enough room left.
    assert measure == {"name": "Measure the site", "run": f"{command} measure {path}"}
    assert report == {
        "name": "Open an issue when a limit is close",
        "env": {"GH_TOKEN": "${{ github.token }}"},
        "run": f"{command} warn {path}",
    }
    assert setup[0]["with"]["persist-credentials"] == "false"
    assert source.count("github.token") == 1 and "secrets." not in source
    assert "continue-on-error" not in source and source.count("if:") == 1
    for workflow in folder.glob("*.yml"):
        writes = "issues: write" in workflow.read_text()
        assert writes == (workflow.name == "site-size.yml"), workflow.name
