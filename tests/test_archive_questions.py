"""Questions answered from small synthetic histories of both published files."""

from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from scripts.archive_questions import main
from src.core.archive_records import early_records, read_reports, read_signals
from src.core.report_artifact import parse_report_artifact

EARLY = "CVE-2026-10001"
SAME_DAY = "CVE-2026-10002"
LATE = "CVE-2026-10003"
LISTED_LONG_AGO = "CVE-2021-10004"
UNLISTED = "CVE-2026-10005"
NEVER_CHECKED = "CVE-2026-10006"
MISSED = "CVE-2026-10007"
OFFLINE = "CVE-2026-10008"
ONLY_BEFORE_PERIOD = "CVE-2026-10009"


def git(*args, stdin=None):
    environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", *map(str, args)],
        input=stdin,
        env=environment,
        capture_output=True,
        check=True,
    ).stdout


def commit(when, files, *, branch="main", parent=None, merge=None):
    """One fast-import commit; a branch's later commits follow its earlier ones."""
    moment = datetime.fromisoformat(f"{when}+00:00")
    lines = [
        f"commit refs/heads/{branch}",
        f"committer Fixture <fixture@example.invalid> {int(moment.timestamp())} +0000",
        "data 0",
    ]
    if parent:
        lines.append(f"from refs/heads/{parent}")
    if merge:
        lines.append(f"merge refs/heads/{merge}")
    stream = "\n".join(lines).encode() + b"\n"
    for path, text in files.items():
        data = text.encode()
        stream += f"M 100644 inline {path}\ndata {len(data)}\n".encode() + data + b"\n"
    return stream + b"\n"


def history(path, *commits):
    git("init", "--quiet", "--initial-branch=main", path)
    git("-C", path, "fast-import", "--quiet", stdin=b"".join(commits))
    return path


def report(generated, *cves):
    """A minimal report; each entry is a CVE or a (CVE, exploitation status)."""
    findings = []
    for number, entry in enumerate(cves or ("CVE-2026-19999",)):
        cve_id, status = entry if isinstance(entry, tuple) else (entry, "active")
        findings.append(
            f"### Finding {number}\n"
            "- **Severity**: high\n"
            f"- **Exploitation Status**: {status}\n"
            "- **Action**: patch\n"
            f"- **CVE IDs**: {cve_id}\n"
        )
    return (
        f"---\nschema_version: 1\nreport_date: {generated[:10]}\n"
        f"generated_at: {generated}Z\n---\n# Exploitation Report\n\n"
        "## Active Exploitation Details\n\n" + "\n".join(findings)
    )


def published(when, *cves):
    return commit(when, {"index.md": report(when, *cves)})


def signals(when, listings, *, status="ok"):
    """A signal file; ``listings`` maps each CVE to its listing date or None."""
    checked_at = f"{when}Z" if status == "ok" else None
    provider = {"status": status, "checked_at": checked_at}
    payload = {
        "schema_version": 1,
        "contract": "exploitation-signals",
        "contract_version": 1,
        "issue_date": when[:10],
        "generated_at": f"{when}Z",
        "window_days": 14,
        "epistemic_disclosure": "Synthetic fixture.",
        "telemetry_providers": {
            name: provider for name in ("cisa_kev", "enisa_euvd", "first_epss")
        },
        "signals": [
            {
                "cve_id": cve_id,
                "tier": "observed_in_reporting",
                "tier_label": "Observed in Security Reporting",
                "signal_reasons": [],
                "cisa_kev": {
                    "listed": listed_on is not None,
                    "date_added": listed_on,
                    "due_date": None,
                    "ransomware_campaign_use": None,
                },
                "enisa_euvd": {
                    "exploited": False,
                    "exploited_since": None,
                    "cvss_base_score": None,
                    "cvss_vector": None,
                    "pre_auth_network": False,
                },
                "epss": {"score": None, "percentile": None, "as_of": None},
                "reporting_velocity": {
                    "current_issue_mentions": 1,
                    "distinct_publishers_24h": 1,
                    "distinct_publishers_7d": 1,
                    "distinct_publishers_14d": 1,
                    "frontline_mdr_publishers": [],
                    "in_the_wild_claim": False,
                    "waf_or_emergency_mitigation_cue": False,
                    "poc_or_weaponization_cue": False,
                },
                "supporting_items": [],
            }
            for cve_id, listed_on in listings.items()
        ],
    }
    return commit(when, {"cve-signals.json": json.dumps(payload)})


def compare(reports, digest, since="2026-03-01"):
    records = early_records(
        read_reports(reports, "main"),
        read_signals(digest, "main"),
        date.fromisoformat(since),
    )
    return {record.cve_id: record.to_dict() for record in records}


@pytest.fixture(scope="module")
def repositories(tmp_path_factory):
    """One history holding every result; the period starts on 4 March."""
    root = tmp_path_factory.mktemp("histories")
    reports = history(
        root / "reports",
        commit("2026-02-27T09:00:00", {"index.md": f"# Older format\n{EARLY}\n"}),
        published("2026-03-01T09:00:00", (EARLY, "potential"), ONLY_BEFORE_PERIOD),
        published("2026-03-04T09:00:00", SAME_DAY, EARLY),
        published(
            "2026-03-08T09:00:00",
            LATE,
            LISTED_LONG_AGO,
            UNLISTED,
            NEVER_CHECKED,
            OFFLINE,
        ),
    )
    digest = history(
        root / "digest",
        signals(
            "2026-03-05T12:00:00",
            {SAME_DAY: "2026-03-04", EARLY: "2026-03-05", UNLISTED: None},
        ),
        # EARLY, SAME_DAY and UNLISTED leave the rolling window here.
        signals(
            "2026-03-06T12:00:00",
            {LATE: "2026-03-06", LISTED_LONG_AGO: "2021-01-01", MISSED: "2026-03-06"},
        ),
        signals(
            "2026-03-09T12:00:00", {OFFLINE: None, UNLISTED: None}, status="offline"
        ),
    )
    return reports, digest


@pytest.fixture(scope="module")
def records(repositories):
    return compare(*repositories, since="2026-03-04")


@pytest.mark.parametrize(
    ("cve_id", "result", "lead_days"),
    [
        (EARLY, "reported_first", 4),
        (SAME_DAY, "same_day", 0),
        (LATE, "confirmed_first", -2),
        (LISTED_LONG_AGO, "confirmed_before_archive", None),
        (UNLISTED, "not_confirmed", None),
        (NEVER_CHECKED, "confirmation_unknown", None),
        (MISSED, "missed", None),
        (OFFLINE, "source_unavailable", None),
    ],
)
def test_every_cve_in_the_period_gets_one_fixed_result(
    records, cve_id, result, lead_days
):
    assert len(records) == 8
    assert (records[cve_id]["result"], records[cve_id]["lead_days"]) == (
        result,
        lead_days,
    )


def test_record_names_the_commits_and_the_wording_behind_its_dates(
    repositories, records
):
    reports, digest = repositories
    assert records[EARLY] == {
        "cve_id": EARLY,
        "first_reported_at": "2026-03-01T09:00:00Z",
        "first_reported_commit": git("-C", reports, "rev-parse", "main~2")
        .decode()
        .strip(),
        "exploitation_status_at_first_report": "potential",
        "days_without_report_before": 0,
        "confirmation_source": "cisa_kev",
        "confirmed_on": "2026-03-05",
        "confirmation_checked_at": "2026-03-05T12:00:00Z",
        "confirmation_commit": git("-C", digest, "rev-parse", "main~2")
        .decode()
        .strip(),
        "result": "reported_first",
        "lead_days": 4,
    }
    assert records[LATE]["days_without_report_before"] == 3


def test_an_offline_check_does_not_replace_an_earlier_answer(records):
    assert records[UNLISTED]["confirmation_checked_at"] == "2026-03-05T12:00:00Z"
    assert records[OFFLINE]["confirmation_checked_at"] is None


def test_cve_that_leaves_the_signal_window_keeps_its_listing(tmp_path):
    reports = history(tmp_path / "r", published("2026-03-01T09:00:00", EARLY))
    digest = history(
        tmp_path / "d",
        signals("2026-03-03T12:00:00", {EARLY: "2026-03-03"}),
        signals("2026-03-20T12:00:00", {}),
    )
    assert compare(reports, digest)[EARLY]["result"] == "reported_first"


def test_dated_reports_alone_would_give_a_wrong_first_date(tmp_path):
    """The dated page keeps the day's last report, which dropped the CVE."""
    morning = report("2026-03-02T08:00:00", EARLY)
    evening = report("2026-03-02T20:00:00", SAME_DAY)
    later = report("2026-03-05T08:00:00", EARLY)
    reports = history(
        tmp_path / "r",
        commit(
            "2026-03-02T08:00:00",
            {"index.md": morning, "reports/2026-03-02.md": morning},
        ),
        commit(
            "2026-03-02T20:00:00",
            {"index.md": evening, "reports/2026-03-02.md": evening},
        ),
        commit(
            "2026-03-05T08:00:00",
            {"index.md": later, "reports/2026-03-05.md": later},
        ),
    )
    digest = history(
        tmp_path / "d", signals("2026-03-04T12:00:00", {EARLY: "2026-03-04"})
    )
    dated = [
        parse_report_artifact(
            git("-C", reports, "show", f"main:reports/{day}.md").decode()
        )
        for day in ("2026-03-02", "2026-03-05")
    ]
    first_dated = min(
        item.report_date
        for item in dated
        if any(EARLY in finding.cve_ids for finding in item.findings)
    )
    # From dated pages this CVE looks a day late; readers saw it two days early.
    assert first_dated == date(2026, 3, 5)
    record = compare(reports, digest)[EARLY]
    assert record["first_reported_at"] == "2026-03-02T08:00:00Z"
    assert (record["result"], record["lead_days"]) == ("reported_first", 2)


def test_a_later_edit_does_not_backdate_the_cve_it_adds(tmp_path):
    original = report("2026-03-01T09:00:00", SAME_DAY)
    edited = report("2026-03-01T09:00:00", SAME_DAY, EARLY)
    reports = history(
        tmp_path / "r",
        commit("2026-03-01T09:00:00", {"index.md": original}),
        commit("2026-03-04T09:00:00", {"index.md": edited}),
    )
    digest = history(
        tmp_path / "d", signals("2026-03-03T12:00:00", {EARLY: "2026-03-03"})
    )
    assert compare(reports, digest)[EARLY]["result"] == "confirmed_first"


def test_a_side_branch_version_counts_only_once_merged(tmp_path):
    unpublished = {"index.md": report("2026-03-02T09:00:00", EARLY)}
    reports = history(
        tmp_path / "r",
        published("2026-03-01T09:00:00", SAME_DAY),
        commit("2026-03-02T09:00:00", unpublished, branch="side", parent="main"),
        commit("2026-03-05T09:00:00", unpublished, merge="side"),
    )
    digest = history(
        tmp_path / "d", signals("2026-03-04T12:00:00", {EARLY: "2026-03-04"})
    )
    record = compare(reports, digest)[EARLY]
    assert record["first_reported_at"] == "2026-03-05T09:00:00Z"


def ask(reports, digest, *extra):
    return main(
        [
            "early",
            f"--report-repo={reports}",
            "--report-ref=main",
            f"--digest-repo={digest}",
            "--digest-ref=main",
            "--since=2026-03-04",
            *extra,
        ]
    )


def test_printed_answer_shows_every_count_and_what_it_read(repositories, capsys):
    reports, digest = repositories
    assert ask(reports, digest) == 0
    printed = capsys.readouterr().out
    for result in (
        "reported_first",
        "same_day",
        "confirmed_first",
        "confirmed_before_archive",
        "not_confirmed",
        "confirmation_unknown",
        "missed",
        "source_unavailable",
    ):
        assert f"\n{result:<25}    1  " in printed
    for repository in repositories:
        assert git("-C", repository, "rev-parse", "main").decode().strip() in printed
    for line in (
        "Period: 2026-03-04 to 2026-03-09 (UTC)",
        "1 earlier versions use an older format and are not read",
        "2 of 6 days in the period have a report",
        "CVEs reported only before the period, not counted: 1",
        "Lead days for reported_first: 4\n  0 of 1 described exploitation",
        f"{LATE}: first reported 2026-03-08 after 3 without one (confirmed_first)",
        "read as published at the time",
        "named only in a report's source coverage list was not reported",
    ):
        assert line in printed


def test_json_answer_keeps_counts_beside_records_and_ignores_git_overrides(
    repositories, capsys, monkeypatch
):
    monkeypatch.setenv("GIT_DIR", "/nonexistent")
    assert ask(*repositories, "--json") == 0
    answer = json.loads(capsys.readouterr().out)
    assert len(answer["records"]) == sum(answer["counts"].values()) == 8
    assert answer["lead_days"] == [4]


def test_unreadable_versions_are_reported_not_hidden(tmp_path, capsys):
    reports = history(
        tmp_path / "r",
        published("2026-03-04T09:00:00", EARLY),
        commit("2026-03-05T09:00:00", {"index.md": "broken"}),
    )
    digest = history(
        tmp_path / "d",
        signals("2026-03-04T12:00:00", {EARLY: None}),
        commit("2026-03-05T12:00:00", {"cve-signals.json": "{}"}),
    )
    assert ask(reports, digest) == 0
    printed = capsys.readouterr().out
    for name, repository in (("report", reports), ("signal", digest)):
        head = git("-C", repository, "rev-parse", "main").decode().strip()
        assert f"unreadable {name} versions were skipped: {head}" in printed


@pytest.mark.parametrize("shallow", ["reports", "digest"])
def test_shallow_clone_is_refused(repositories, tmp_path, capsys, shallow):
    chosen = dict(zip(("reports", "digest"), repositories))
    clone = tmp_path / "clone"
    git("clone", "--quiet", "--depth=1", f"file://{chosen[shallow]}", clone)
    chosen[shallow] = clone
    assert ask(**chosen) == 2
    captured = capsys.readouterr()
    assert "shallow clone" in captured.err
    assert captured.out == ""


def test_a_run_changes_no_file_in_either_repository(repositories, capsys):
    def contents():
        return {
            path: (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).digest())
            for repository in repositories
            for path in Path(repository).rglob("*")
            if path.is_file()
        }

    before = contents()
    assert ask(*repositories) == 0
    assert contents() == before
