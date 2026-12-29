"""Unit tests for deterministic 30-day longitudinal archive trends."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone


from src.core.archive_trends import (
    DEFAULT_WINDOW_DAYS,
    RECURRING_CVE_LIMIT,
    TRENDS_SCHEMA_VERSION,
    build_archive_trends,
)
from src.core.report_artifact import (
    Action,
    ExploitationStatus,
    Finding,
    ReportArtifact,
    Severity,
)

PUBLIC_ROOT = "https://sentryinsight.ricomanifesto.com/"


def _artifact(
    report_date: date,
    cve_groups: list[list[str]],
    *,
    hour: int = 18,
) -> ReportArtifact:
    findings = tuple(
        Finding(
            title=f"Finding {index + 1} on {report_date.isoformat()}",
            slug=f"finding-{index + 1}",
            severity=Severity.HIGH,
            exploitation_status=ExploitationStatus.ACTIVE,
            action=Action.PATCH,
            cve_ids=tuple(cves),
        )
        for index, cves in enumerate(cve_groups)
    )
    generated_at = datetime(
        report_date.year,
        report_date.month,
        report_date.day,
        hour,
        0,
        0,
        tzinfo=timezone.utc,
    )
    return ReportArtifact(
        schema_version=5,
        report_date=report_date,
        generated_at=generated_at,
        body="",
        source="",
        findings=findings,
    )


def test_single_report_archive_emits_null_unmeasured_baseline_and_prior_comparison():
    current = _artifact(date(2026, 12, 23), [["CVE-2026-1001", "CVE-2026-1002"]])

    trends = build_archive_trends(current, [], public_root=PUBLIC_ROOT)

    assert type(trends["schema_version"]) is int
    assert trends["schema_version"] == TRENDS_SCHEMA_VERSION == 1
    assert trends["as_of_report_date"] == "2026-12-23"
    assert trends["generated_at"] == "2026-12-23T18:00:00Z"
    assert trends["window_days"] == DEFAULT_WINDOW_DAYS == 30
    assert trends["corpus_report_dates"] == 1
    assert trends["earliest_report_date"] == "2026-12-23"
    assert trends["latest_report_date"] == "2026-12-23"

    window = trends["current_window"]
    assert window["start_date"] == "2026-11-24"
    assert window["end_date"] == "2026-12-23"
    assert window["report_date_count"] == 1
    assert window["missing_date_count"] == 29
    assert len(window["missing_dates"]) == 29
    assert "2026-12-23" not in window["missing_dates"]
    assert window["missing_dates"][0] == "2026-11-24"
    assert window["missing_dates"][-1] == "2026-12-22"
    assert window["distinct_cve_count"] == 2
    assert window["distinct_cves_per_report_date"] == 2.0
    assert window["mean_cves_per_report_date"] == 2.0
    assert window["recurring_cve_count"] == 0
    assert window["newly_observed_cve_count"] is None
    assert window["unmeasured_reason"] == "no_pre_window_baseline"

    prior = trends["prior_window_comparison"]
    assert prior["start_date"] == "2026-10-25"
    assert prior["end_date"] == "2026-11-23"
    assert prior["report_date_count"] == 0
    assert prior["missing_date_count"] == 30
    assert prior["distinct_cve_count"] is None
    assert prior["distinct_cves_per_report_date"] is None
    assert prior["mean_cves_per_report_date"] is None
    assert prior["comparison_state"] == "unmeasured"
    assert prior["unmeasured_reason"] == "no_prior_window_reports"
    assert prior["distinct_cve_delta"] is None
    assert prior["distinct_cves_per_report_date_delta"] is None
    assert prior["mean_cves_per_report_date_delta"] is None

    assert trends["recurring_cves"] == []
    assert trends["newly_observed_cves"] == []


def test_archive_starting_within_prior_window_marks_prior_comparison_unmeasured():
    as_of = date(2026, 12, 23)
    # Current window: 2026-11-24..2026-12-23; prior window: 2026-10-25..2026-11-23.
    # Earliest report is 2026-11-10 (inside prior window -> baseline exists for
    # newly_observed_cve_count, but prior window comparison stays unmeasured).
    archived = [
        _artifact(date(2026, 11, 10), [["CVE-2026-2001"]]),
        _artifact(date(2026, 11, 20), [["CVE-2026-2002"]]),
        _artifact(date(2026, 12, 10), [["CVE-2026-2001", "CVE-2026-2003"]]),
    ]
    current = _artifact(as_of, [["CVE-2026-2003", "CVE-2026-2004"]])

    trends = build_archive_trends(current, archived, public_root=PUBLIC_ROOT)

    window = trends["current_window"]
    assert window["newly_observed_cve_count"] == 2
    assert window["unmeasured_reason"] is None

    prior = trends["prior_window_comparison"]
    assert prior["report_date_count"] == 2
    assert prior["distinct_cve_count"] == 2
    assert prior["comparison_state"] == "unmeasured"
    assert prior["unmeasured_reason"] == "archive_starts_within_prior_window"
    assert prior["distinct_cve_delta"] is None
    assert prior["distinct_cves_per_report_date_delta"] is None
    assert prior["mean_cves_per_report_date_delta"] is None

    assert [row["cve_id"] for row in trends["newly_observed_cves"]] == [
        "CVE-2026-2004",
        "CVE-2026-2003",
    ]
    assert trends["newly_observed_cves"][0]["latest_report_url"] == (
        f"{PUBLIC_ROOT}#cve-2026-2004"
    )
    assert trends["recurring_cves"] == [
        {
            "cve_id": "CVE-2026-2003",
            "window_report_dates": 2,
            "total_archive_dates": 2,
            "first_reported_date": "2026-12-10",
            "latest_reported_date": "2026-12-23",
            "latest_report_url": f"{PUBLIC_ROOT}#cve-2026-2003",
        }
    ]


def test_complete_60_day_archive_emits_measured_comparison_with_zero_missing_dates():
    as_of = date(2026, 12, 23)
    start_60 = as_of - timedelta(days=59)  # 2026-10-25
    archived: list[ReportArtifact] = []
    for offset in range(59):
        day = start_60 + timedelta(days=offset)
        if offset < 30:
            # Prior window: 1 unique CVE per day -> 30 distinct CVEs.
            archived.append(_artifact(day, [[f"CVE-2026-{3000 + offset}"]]))
        else:
            # Current window archived days: 2 CVEs per day (1 shared recurring + 1 new).
            archived.append(
                _artifact(day, [["CVE-2026-3000", f"CVE-2026-{4000 + offset}"]])
            )
    current = _artifact(as_of, [["CVE-2026-3000", "CVE-2026-4099"]])

    trends = build_archive_trends(current, archived, public_root=PUBLIC_ROOT)

    window = trends["current_window"]
    assert window["report_date_count"] == 30
    assert window["missing_date_count"] == 0
    assert window["missing_dates"] == []
    assert window["distinct_cve_count"] == 31
    assert window["newly_observed_cve_count"] == 30
    assert window["unmeasured_reason"] is None

    prior = trends["prior_window_comparison"]
    assert prior["report_date_count"] == 30
    assert prior["missing_date_count"] == 0
    assert prior["missing_dates"] == []
    assert prior["distinct_cve_count"] == 30
    assert prior["comparison_state"] == "measured"
    assert prior["unmeasured_reason"] is None
    assert prior["distinct_cve_delta"] == 1
    assert prior["distinct_cves_per_report_date"] == 1.0
    assert prior["mean_cves_per_report_date"] == 1.0
    assert prior["distinct_cves_per_report_date_delta"] == 0.03
    assert prior["mean_cves_per_report_date_delta"] == 1.0


def test_partial_date_coverage_and_true_zero_prior_cves_preserve_0_vs_null_semantics():
    as_of = date(2026, 12, 23)
    # Earliest report is before prior_start (2026-10-25), prior window has
    # reports with ZERO CVEs (true 0, NOT null!), and both windows have gaps.
    archived = [
        _artifact(date(2026, 10, 1), [["CVE-2026-5001"]]),
        _artifact(date(2026, 10, 26), [[]]),
        _artifact(date(2026, 11, 5), [[]]),
        _artifact(date(2026, 12, 1), [["CVE-2026-5001", "CVE-2026-5002"]]),
    ]
    current = _artifact(as_of, [["CVE-2026-5002"]])

    trends = build_archive_trends(current, archived, public_root=PUBLIC_ROOT)

    prior = trends["prior_window_comparison"]
    assert prior["comparison_state"] == "partial_date_coverage"
    assert prior["unmeasured_reason"] is None
    assert prior["report_date_count"] == 2
    assert prior["missing_date_count"] == 28
    assert prior["current_window_missing_date_count"] == 28
    assert prior["distinct_cve_count"] == 0
    assert prior["distinct_cves_per_report_date"] == 0.0
    assert prior["mean_cves_per_report_date"] == 0.0
    assert prior["distinct_cve_delta"] == 2
    assert prior["distinct_cves_per_report_date_delta"] == 1.0
    assert prior["mean_cves_per_report_date_delta"] == 1.5


def test_reports_dated_after_the_current_one_are_not_counted():
    current = _artifact(date(2026, 12, 10), [["CVE-2026-1001"]])
    earlier = _artifact(date(2026, 12, 9), [["CVE-2026-1001", "CVE-2026-1002"]])
    later = [
        _artifact(date(2026, 12, 11), [["CVE-2026-1001", "CVE-2026-1003"]]),
        _artifact(date(2026, 12, 20), [["CVE-2026-1002", "CVE-2026-1003"]]),
    ]

    trends = build_archive_trends(current, [earlier, *later], public_root=PUBLIC_ROOT)

    # The earlier report counts, and both later ones leave no trace.
    assert trends["corpus_report_dates"] == 2
    assert trends["latest_report_date"] == "2026-12-10"
    assert trends["current_window"]["report_date_count"] == 2
    [recurring] = trends["recurring_cves"]
    assert recurring["cve_id"] == "CVE-2026-1001"
    assert recurring["total_archive_dates"] == 2
    assert trends == build_archive_trends(current, [earlier], public_root=PUBLIC_ROOT)


def test_recurring_cves_ordering_dedup_within_day_bounding_and_anchor_urls():
    as_of = date(2026, 12, 23)
    # Build 12 recurring CVEs with tie-break cases:
    # - CVE-2026-7001: 3 window dates, 5 total dates (latest on archived date)
    # - CVE-2026-7002: 3 window dates, 3 total dates (latest on current date)
    # - CVE-2026-7003: 2 window dates, 4 total dates (also duplicated within one day)
    # - CVE-2026-7004..7012: 2 window dates, 2 total dates (alphabetical tie-break)
    archived = [
        _artifact(date(2026, 9, 1), [["CVE-2026-7001", "CVE-2026-7003"]]),
        _artifact(date(2026, 9, 2), [["CVE-2026-7001", "CVE-2026-7003"]]),
        _artifact(
            date(2026, 12, 10),
            [
                ["CVE-2026-7001", "CVE-2026-7002"],
                # Same CVE repeated in a second finding on the same day counts once.
                ["CVE-2026-7003"],
                ["CVE-2026-7003"],
                [f"CVE-2026-{7004 + i}" for i in range(9)],
            ],
        ),
        _artifact(
            date(2026, 12, 15),
            [
                ["CVE-2026-7001", "CVE-2026-7002", "CVE-2026-7003"],
                [f"CVE-2026-{7004 + i}" for i in range(9)],
            ],
        ),
        _artifact(date(2026, 12, 20), [["CVE-2026-7001"]]),
    ]
    current = _artifact(as_of, [["CVE-2026-7002"]])

    trends = build_archive_trends(current, archived, public_root=PUBLIC_ROOT)

    assert trends["current_window"]["recurring_cve_count"] == 12
    recurring = trends["recurring_cves"]
    assert len(recurring) == RECURRING_CVE_LIMIT == 10

    assert [row["cve_id"] for row in recurring] == [
        "CVE-2026-7001",
        "CVE-2026-7002",
        "CVE-2026-7003",
        "CVE-2026-7004",
        "CVE-2026-7005",
        "CVE-2026-7006",
        "CVE-2026-7007",
        "CVE-2026-7008",
        "CVE-2026-7009",
        "CVE-2026-7010",
    ]

    assert recurring[0] == {
        "cve_id": "CVE-2026-7001",
        "window_report_dates": 3,
        "total_archive_dates": 5,
        "first_reported_date": "2026-09-01",
        "latest_reported_date": "2026-12-20",
        "latest_report_url": f"{PUBLIC_ROOT}reports/2026-12-20.html#cve-2026-7001",
    }
    assert recurring[1] == {
        "cve_id": "CVE-2026-7002",
        "window_report_dates": 3,
        "total_archive_dates": 3,
        "first_reported_date": "2026-12-10",
        "latest_reported_date": "2026-12-23",
        "latest_report_url": f"{PUBLIC_ROOT}#cve-2026-7002",
    }
    assert recurring[2]["window_report_dates"] == 2
    assert recurring[2]["total_archive_dates"] == 4
