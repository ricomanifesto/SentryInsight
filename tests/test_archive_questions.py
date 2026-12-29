"""Questions answered from small synthetic histories of both published files."""

from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tracemalloc

import pytest
from test_reporting_connections import _make_schema5_report
from test_version_references import source

from scripts.archive_questions import main
from src.core.archive_months import (
    Month,
    findings_split,
    most_reported,
    new_to_archive,
    read_dated_issues,
    read_dated_reports,
    rose,
)
from src.core.archive_records import (
    early_records,
    first_reports,
    read_reports,
    read_signals,
)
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


def dated_history(path, days, text=""):
    """A repository with one report version and one dated report on each day."""
    return history(
        path,
        *(
            commit(
                f"2026-03-{day:02d}T09:00:00",
                {
                    name: report(f"2026-03-{day:02d}T09:00:00", f"CVE-2026-2{day:04d}")
                    + text
                    for name in ("index.md", f"reports/2026-03-{day:02d}.md")
                },
            )
            for day in range(1, days + 1)
        ),
    )


def test_a_longer_history_starts_no_more_git_processes(tmp_path, monkeypatch):
    started = []
    real_popen = subprocess.Popen

    def counted(command, *args, **kwargs):
        started.append(command)
        return real_popen(command, *args, **kwargs)

    processes = {}
    for days in (3, 24):
        reports = dated_history(tmp_path / str(days), days)
        monkeypatch.setattr(subprocess, "Popen", counted)
        for name, read in (
            ("every version", lambda: read_reports(reports, "main").runs),
            (
                "dated files",
                lambda: read_dated_reports(
                    reports, "main", Month(date(2026, 3, 1))
                ).reports,
            ),
        ):
            started.clear()
            assert len(read()) == days
            processes.setdefault(name, []).append(len(started))
        monkeypatch.undo()
    for name, (short, long) in processes.items():
        assert 0 < short == long, f"{name}: {short} processes became {long}"


def test_reading_a_longer_history_does_not_hold_more_text(tmp_path):
    long_text = "\n## Notes\n\n" + "Published prose about the flaw. " * 6000
    peaks = {}
    for days in (4, 16):
        reports = dated_history(tmp_path / str(days), days, long_text)
        for name, read in (
            ("every version", lambda: read_reports(reports, "main").runs),
            (
                "dated files",
                lambda: read_dated_reports(
                    reports, "main", Month(date(2026, 3, 1))
                ).reports,
            ),
        ):
            tracemalloc.start()
            try:
                assert len(read()) == days
                peaks.setdefault(name, []).append(tracemalloc.get_traced_memory()[1])
            finally:
                tracemalloc.stop()
    for name, (short, long) in peaks.items():
        # The longest texts in use at once stay the same for twelve more versions.
        assert long - short < len(long_text), f"{name}: {short} bytes became {long}"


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


def test_every_run_on_a_day_after_a_gap_carries_that_gap(tmp_path):
    reports = history(
        tmp_path / "r",
        published("2026-03-01T09:00:00", SAME_DAY),
        published("2026-03-05T09:00:00", SAME_DAY),
        published("2026-03-05T18:00:00", EARLY),
        published("2026-03-06T09:00:00", LATE),
    )
    first = first_reports(read_reports(reports, "main").runs)
    gaps = {cve_id: item.days_without_report_before for cve_id, item in first.items()}
    assert gaps == {SAME_DAY: 0, EARLY: 3, LATE: 0}


# Monthly questions. April has 16 report dates and May 20; June is running.
APRIL, MAY, JUNE = (Month.parse(f"2026-0{number}") for number in (4, 5, 6))
STEADY = "CVE-2026-20001"
RISING = "CVE-2026-20002"
FADING = "CVE-2026-20003"
DROPPED = "CVE-2026-20004"


def schema5(day, *cves):
    """The current report format, with its CVEs in one finding."""
    return _make_schema5_report(
        report_date=day,
        articles=[source(f"Advisory about {', '.join(cves)}")],
        cves=cves,
    )


def issue(*articles):
    """A digest issue; each article is (id, source, title)."""
    return json.dumps(
        {
            "articles": [
                {"id": article_id, "source": name, "title": title, "summary": None}
                for article_id, name, title in articles
            ]
        }
    )


def month_days(month, count):
    return [f"{month}-{day:02}" for day in range(1, count + 1)]


@pytest.fixture(scope="module")
def monthly(tmp_path_factory):
    root = tmp_path_factory.mktemp("monthly")
    dated = {}
    for number, day in enumerate(month_days("2026-04", 16)):
        cves = [STEADY, FADING] + ([RISING] if number < 4 else [])
        dated[day] = report(f"{day}T09:00:00", *cves)
    for number, day in enumerate(month_days("2026-05", 20)):
        # One report lists the same CVE in two findings.
        cves = [STEADY, RISING, RISING] if number < 10 else [STEADY]
        dated[day] = report(f"{day}T09:00:00", *cves)
    files = {f"reports/{day}.md": text for day, text in dated.items()}
    files["index.md"] = report(
        "2026-06-16T09:00:00", (STEADY, "unknown"), ("CVE-2026-20009", "observed")
    )
    files["reports/2026-03-05.md"] = report("2026-03-05T09:00:00", STEADY)
    files.update(
        {
            f"reports/{day}.md": report(f"{day}T09:00:00", STEADY)
            for day in month_days("2026-06", 15)
        }
    )
    reports = history(root / "reports", commit("2026-06-16T09:00:00", files))
    repeated = ("reporting-1", "Alpha", f"{RISING} exploited")
    issues = {
        "2026-04-01": issue(repeated, ("reporting-2", "Beta", f"{RISING} patch")),
        "2026-05-01": issue(
            ("reporting-3", "Alpha", f"{RISING} again"),
            ("reporting-4", "Gamma", f"{RISING} from a new source"),
        ),
        "2026-05-02": issue(("reporting-3", "Alpha", f"{RISING} again")),
        "2026-06-02": issue(("reporting-5", "Alpha", "No identifier")),
    }
    digest = history(
        root / "digest",
        commit(
            "2026-06-02T09:00:00",
            {f"archive/{day}/index.json": text for day, text in issues.items()},
        ),
    )
    return reports, digest


def read_months(repositories, *months):
    reports, digest = repositories
    return (
        read_dated_reports(reports, "main", *months),
        read_dated_issues(digest, "main", *months),
    )


def test_most_reported_counts_dates_and_distinct_articles_once(monthly):
    answer = most_reported(*read_months(monthly, MAY), MAY)
    assert answer["status"] == ["answered"]
    assert [
        (row["cve_id"], len(row["report_dates"]), row["digest_articles"])
        for row in answer["cves"]
    ] == [(STEADY, 20, 0), (RISING, 10, 2)]
    (coverage,) = answer["reports"]
    assert (coverage["distinct_cves"], coverage["findings"]) == (2, 40)
    assert coverage["days_without_report"] == 11


def test_rose_compares_shares_and_only_the_sources_both_months_had(monthly):
    answer = rose(*read_months(monthly, MAY, APRIL), MAY, APRIL)
    assert answer["status"] == ["answered"]
    assert answer["digest_comparison"] == {
        "status": ["source_mix_changed"],
        "sources_compared": ["Alpha"],
        "sources_left_out": ["Beta", "Gamma"],
    }
    # STEADY is on more dates in May but the same share, so it did not rise.
    assert answer["cves"] == [
        {
            "cve_id": RISING,
            "report_dates": 10,
            "report_dates_against": 4,
            "share": 0.5,
            "share_against": 0.25,
            "rise": 0.25,
            "digest_articles": 1,
            "digest_articles_against": 1,
        }
    ]


def test_no_shared_source_gives_the_reason_instead_of_a_count(monthly, tmp_path):
    reports, _ = monthly
    digest = history(
        tmp_path / "d",
        commit(
            "2026-06-01T09:00:00",
            {
                "archive/2026-04-01/index.json": issue(("a", "Alpha", RISING)),
                "archive/2026-05-01/index.json": issue(("b", "Beta", RISING)),
                "archive/2026-06-01/index.json": issue(),
            },
        ),
    )
    (row,) = rose(*read_months((reports, digest), MAY, APRIL), MAY, APRIL)["cves"]
    assert row["digest_articles"] == "source_mix_changed"
    assert row["digest_articles_against"] == "source_mix_changed"


def test_a_digest_that_stops_mid_month_is_not_compared(monthly, tmp_path):
    reports, _ = monthly
    digest = history(
        tmp_path / "d",
        commit(
            "2026-05-09T09:00:00",
            {
                "archive/2026-04-01/index.json": issue(("a", "Alpha", RISING)),
                "archive/2026-05-09/index.json": issue(("b", "Alpha", RISING)),
            },
        ),
    )
    answer = rose(*read_months((reports, digest), MAY, APRIL), MAY, APRIL)
    assert answer["digest_comparison"]["status"] == ["partial_month"]
    assert answer["cves"][0]["digest_articles"] == "partial_month"


@pytest.mark.parametrize(
    ("month", "against", "status"),
    [
        ("2026-05", "2026-03", ["insufficient_coverage"]),
        ("2026-03", "2026-05", ["insufficient_coverage"]),
        ("2026-06", "2026-05", ["partial_month"]),
        ("2026-07", "2026-05", ["insufficient_coverage", "partial_month"]),
    ],
)
def test_rose_refuses_by_name_and_gives_no_ranking(monthly, month, against, status):
    months = Month.parse(month), Month.parse(against)
    answer = rose(*read_months(monthly, *months), *months)
    assert answer["status"] == status
    assert "cves" not in answer


def test_a_running_month_is_judged_by_the_last_date_read(monthly):
    answer = most_reported(*read_months(monthly, JUNE), JUNE)
    assert answer["status"] == ["partial_month"]
    assert len(answer["cves"][0]["report_dates"]) == 16
    assert answer["reports"][0]["days_without_report"] == 0


def test_each_report_format_is_counted_but_two_formats_are_not_compared(
    tmp_path, capsys
):
    old = report("2026-04-01T09:00:00", STEADY).replace(
        "schema_version: 1\n",
        "schema_version: 2\ndigest_issue_url: "
        "https://sentrydigest.ricomanifesto.com/archive/2026-04-01/\n",
    )
    old += "- **Reporting**: [Fixture — Advisory](https://example.test/a)\n"
    files = {
        f"reports/{day}.md": old.replace("2026-04-01", day)
        for day in month_days("2026-04", 15)
    }
    files.update(
        {
            f"reports/{day}.md": schema5(day, STEADY, RISING)
            for day in month_days("2026-05", 15)
        }
    )
    files["index.md"] = schema5("2026-05-31", STEADY, RISING)
    repositories = (
        history(tmp_path / "r", commit("2026-05-31T12:00:00", files)),
        history(
            tmp_path / "d",
            commit("2026-05-31T12:00:00", {"archive/2026-05-31/index.json": issue()}),
        ),
    )
    months = read_months(repositories, MAY, APRIL)
    for month, expected in ((APRIL, {STEADY: 15}), (MAY, {STEADY: 16, RISING: 16})):
        answer = most_reported(*months, month)
        assert answer["status"] == ["answered"]
        counts = {row["cve_id"]: len(row["report_dates"]) for row in answer["cves"]}
        assert counts == expected
    answer = rose(*months, MAY, APRIL)
    assert answer["status"] == ["report_format_changed"]
    assert "cves" not in answer
    assert ask_month("rose", repositories, "--month=2026-05", "--against=2026-04") == 0
    printed = capsys.readouterr().out
    assert "Status: report_format_changed\n" in printed
    assert "0 findings list no CVE; report format 5\n" in printed
    assert "0 findings list no CVE; report format 2\n" in printed
    assert RISING not in printed


def test_new_reads_every_run_not_only_the_last_of_each_day(tmp_path):
    reports = read_reports(
        history(
            tmp_path / "r",
            published("2026-04-30T09:00:00", STEADY),
            published("2026-05-02T08:00:00", STEADY, DROPPED),
            published("2026-05-02T20:00:00", STEADY),
            published("2026-06-01T09:00:00", RISING),
        ),
        "main",
    )
    answer = new_to_archive(reports, MAY)
    assert answer["status"] == ["answered"]
    assert [row["cve_id"] for row in answer["cves"]] == [DROPPED]
    assert new_to_archive(reports, JUNE)["status"] == ["partial_month"]
    empty = new_to_archive(reports, Month.parse("2026-03"))
    assert empty["status"] == ["insufficient_coverage"]
    assert "cves" not in empty


def test_split_keeps_equal_values_of_different_labels_apart(monthly):
    reports, _ = monthly
    answer = findings_split(read_dated_reports(reports, "main", JUNE), JUNE)
    assert answer["findings"] == {
        "severity": {"critical": 0, "high": 17, "medium": 0, "low": 0, "unknown": 0},
        "exploitation_status": {
            "active": 15,
            "observed": 1,
            "potential": 0,
            "not_observed": 0,
            "unknown": 1,
        },
        "action": {
            "patch": 17,
            "mitigate": 0,
            "investigate": 0,
            "monitor": 0,
            "none": 0,
        },
    }


def ask_month(question, repositories, *extra, digest=True):
    reports, issues = repositories
    sources = [f"--report-repo={reports}", "--report-ref=main"]
    if digest:
        sources += [f"--digest-repo={issues}", "--digest-ref=main"]
    return main([question, *sources, *extra])


def test_printed_months_name_what_was_read_and_left_out(monthly, capsys):
    assert ask_month("rose", monthly, "--month=2026-05", "--against=2026-04") == 0
    printed = capsys.readouterr().out
    for repository in monthly:
        head = git("-C", repository, "rev-parse", "main").decode().strip()
        assert f"main at {head}" in printed
    for line in (
        "Which CVEs rose in 2026-05 against 2026-04?\nStatus: answered",
        "20 report dates, 2026-05-01 to 2026-05-20; 11 days without one",
        "Sources left out: Beta, Gamma",
        "50.0% from  25.0%   (10 of 20, was 4 of 16)",
        "keep only the last report of each day",
    ):
        assert line in printed


def test_printed_refusal_names_its_reason(monthly, capsys):
    assert ask_month("rose", monthly, "--month=2026-05", "--against=2026-03") == 0
    printed = capsys.readouterr().out
    assert "Status: insufficient_coverage\n" in printed
    assert "No counts are given for this question" in printed
    assert STEADY not in printed


def test_remaining_questions_print(monthly, capsys):
    assert ask_month("most-reported", monthly, "--month=2026-05", "--top=1") == 0
    assert "1 more not shown" in capsys.readouterr().out
    assert ask_month("split", monthly, "--month=2026-05", digest=False) == 0
    assert "  high             40\n" in capsys.readouterr().out
    assert ask_month("new", monthly, "--month=2026-06", digest=False) == 0
    assert f"2026-06-16  {STEADY}, CVE-2026-20009" in capsys.readouterr().out


def test_techniques_are_refused_not_counted(capsys):
    assert main(["top-techniques", "--json"]) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["status"] == ["no_technique_field"]
    assert answer["read"] == {}


def test_unreadable_month_files_are_named(tmp_path, capsys):
    repositories = (
        history(
            tmp_path / "r",
            commit(
                "2026-05-31T09:00:00",
                {
                    "index.md": report("2026-05-31T09:00:00", STEADY),
                    "reports/2026-05-02.md": "broken",
                },
            ),
        ),
        history(
            tmp_path / "d",
            commit("2026-05-31T09:00:00", {"archive/2026-05-31/index.json": "{}"}),
        ),
    )
    assert ask_month("most-reported", repositories, "--month=2026-05") == 0
    printed = capsys.readouterr().out
    assert "unreadable and not counted: reports/2026-05-02.md" in printed
    assert "unreadable and not counted: archive/2026-05-31/index.json" in printed
    assert "digest articles: insufficient_coverage" in printed
