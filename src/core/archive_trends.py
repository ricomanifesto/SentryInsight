"""Pure longitudinal archive trend calculations for SentryInsight.

All counts are derived strictly from the current report plus retained dated
reports (one report per UTC report date, the last published that day), anchored
at the current report's date. Missing UTC dates are listed explicitly and never
treated as zero activity; unmeasured baselines and comparisons use ``None``
(JSON ``null``) rather than collapsing to ``0``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .public_site import emitted_origin
from .report_artifact import ReportArtifact

TRENDS_SCHEMA_VERSION = 1
DEFAULT_WINDOW_DAYS = 30
RECURRING_CVE_LIMIT = 10
NEWLY_OBSERVED_CVE_LIMIT = 20

EPISTEMIC_DISCLOSURE = (
    "Counts reflect SentryInsight dated reports (one report per UTC report date, "
    "the last published that day) and describe what published reports cited rather "
    "than real-world vulnerability incidence. Missing UTC dates in a window are "
    "listed explicitly and are never treated as zero activity; unmeasured baselines "
    "or prior-window comparisons are emitted as null."
)


def _utc_timestamp(value: datetime) -> str:
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _calendar_dates(start: date, end: date) -> list[date]:
    days = (end - start).days + 1
    return [start + timedelta(days=offset) for offset in range(days)]


def _window_missing_dates(
    start: date, end: date, present_dates: set[date]
) -> list[str]:
    return [
        day.isoformat()
        for day in _calendar_dates(start, end)
        if day not in present_dates
    ]


def _cve_report_url(
    cve_id: str, latest_date: date, as_of: date, public_root: str
) -> str:
    anchor = cve_id.lower()
    if latest_date == as_of:
        return f"{public_root}#{anchor}"
    return f"{public_root}reports/{latest_date.isoformat()}.html#{anchor}"


def _rate_per_report_date(total: int, report_date_count: int) -> float | None:
    if report_date_count <= 0:
        return None
    return round(total / report_date_count, 2)


def _build_corpus(
    current: ReportArtifact, archived: Sequence[ReportArtifact]
) -> list[ReportArtifact]:
    """Assemble one report per UTC date up to ``current.report_date``."""
    by_date: dict[date, ReportArtifact] = {}
    for artifact in sorted(
        archived, key=lambda item: (item.report_date, item.generated_at)
    ):
        if artifact.report_date <= current.report_date:
            by_date[artifact.report_date] = artifact
    by_date[current.report_date] = current
    return [by_date[day] for day in sorted(by_date)]


def build_archive_trends(
    current: ReportArtifact,
    archived: Sequence[ReportArtifact],
    *,
    window_days: int = DEFAULT_WINDOW_DAYS,
    public_root: str | None = None,
    recurring_limit: int = RECURRING_CVE_LIMIT,
    newly_observed_limit: int = NEWLY_OBSERVED_CVE_LIMIT,
) -> dict[str, Any]:
    """Compute the deterministic 30-day longitudinal archive trend payload."""
    if window_days < 1:
        raise ValueError("window_days must be at least 1")

    root = public_root if public_root is not None else emitted_origin("SentryInsight")
    corpus = _build_corpus(current, archived)
    as_of = current.report_date
    earliest_date = corpus[0].report_date
    latest_date = corpus[-1].report_date

    cves_by_date: dict[date, set[str]] = {}
    dates_by_cve: dict[str, list[date]] = {}
    for artifact in corpus:
        day_cves = {
            cve.upper() for finding in artifact.findings for cve in finding.cve_ids
        }
        cves_by_date[artifact.report_date] = day_cves
        for cve in sorted(day_cves):
            dates_by_cve.setdefault(cve, []).append(artifact.report_date)

    current_start = as_of - timedelta(days=window_days - 1)
    current_end = as_of
    current_present = sorted(
        day for day in cves_by_date if current_start <= day <= current_end
    )
    current_present_set = set(current_present)
    current_missing = _window_missing_dates(
        current_start, current_end, current_present_set
    )

    current_window_cves: set[str] = set()
    current_cve_observations = 0
    for day in current_present:
        day_cves = cves_by_date[day]
        current_window_cves.update(day_cves)
        current_cve_observations += len(day_cves)

    current_distinct_count = len(current_window_cves)
    current_distinct_rate = _rate_per_report_date(
        current_distinct_count, len(current_present)
    )
    current_mean_rate = _rate_per_report_date(
        current_cve_observations, len(current_present)
    )

    # Pre-window baseline exists only when at least one retained report precedes
    # current_start. Without a baseline, newly observed counts stay null.
    has_pre_window_baseline = earliest_date < current_start
    if has_pre_window_baseline:
        pre_window_cves = {
            cve
            for day, day_cves in cves_by_date.items()
            if day < current_start
            for cve in day_cves
        }
        new_cve_ids = sorted(current_window_cves - pre_window_cves)
        newly_observed_count: int | None = len(new_cve_ids)
        current_unmeasured_reason: str | None = None
    else:
        new_cve_ids = []
        newly_observed_count = None
        current_unmeasured_reason = "no_pre_window_baseline"

    prior_end = current_start - timedelta(days=1)
    prior_start = current_start - timedelta(days=window_days)
    prior_present = sorted(
        day for day in cves_by_date if prior_start <= day <= prior_end
    )
    prior_present_set = set(prior_present)
    prior_missing = _window_missing_dates(prior_start, prior_end, prior_present_set)
    prior_report_count = len(prior_present)

    if prior_report_count > 0:
        prior_window_cves: set[str] = set()
        prior_cve_observations = 0
        for day in prior_present:
            day_cves = cves_by_date[day]
            prior_window_cves.update(day_cves)
            prior_cve_observations += len(day_cves)
        prior_distinct = len(prior_window_cves)
        prior_distinct_count: int | None = prior_distinct
        prior_distinct_rate = _rate_per_report_date(prior_distinct, prior_report_count)
        prior_mean_rate = _rate_per_report_date(
            prior_cve_observations, prior_report_count
        )
    else:
        prior_distinct_count = None
        prior_distinct_rate = None
        prior_mean_rate = None

    if prior_report_count == 0:
        comparison_state = "unmeasured"
        prior_unmeasured_reason: str | None = "no_prior_window_reports"
        distinct_cve_delta: int | None = None
        distinct_rate_delta: float | None = None
        mean_rate_delta: float | None = None
    elif earliest_date > prior_start:
        comparison_state = "unmeasured"
        prior_unmeasured_reason = "archive_starts_within_prior_window"
        distinct_cve_delta = None
        distinct_rate_delta = None
        mean_rate_delta = None
    else:
        comparison_state = (
            "partial_date_coverage"
            if (current_missing or prior_missing)
            else "measured"
        )
        prior_unmeasured_reason = None
        assert prior_distinct_count is not None
        assert current_distinct_rate is not None and prior_distinct_rate is not None
        assert current_mean_rate is not None and prior_mean_rate is not None
        distinct_cve_delta = current_distinct_count - prior_distinct_count
        distinct_rate_delta = round(current_distinct_rate - prior_distinct_rate, 2)
        mean_rate_delta = round(current_mean_rate - prior_mean_rate, 2)

    recurring_rows: list[dict[str, Any]] = []
    for cve_id in current_window_cves:
        all_dates = dates_by_cve[cve_id]
        window_dates = [day for day in all_dates if current_start <= day <= current_end]
        if len(window_dates) < 2:
            continue
        latest_cve_date = all_dates[-1]
        recurring_rows.append(
            {
                "cve_id": cve_id,
                "window_report_dates": len(window_dates),
                "total_archive_dates": len(all_dates),
                "first_reported_date": all_dates[0].isoformat(),
                "latest_reported_date": latest_cve_date.isoformat(),
                "latest_report_url": _cve_report_url(
                    cve_id, latest_cve_date, as_of, root
                ),
            }
        )
    recurring_rows.sort(
        key=lambda row: (
            -int(row["window_report_dates"]),
            -int(row["total_archive_dates"]),
            str(row["cve_id"]),
        )
    )
    recurring_cve_count = len(recurring_rows)
    recurring_cves = recurring_rows[:recurring_limit]

    newly_observed_rows: list[dict[str, Any]] = []
    for cve_id in new_cve_ids:
        all_dates = dates_by_cve[cve_id]
        window_dates = [day for day in all_dates if current_start <= day <= current_end]
        latest_cve_date = all_dates[-1]
        newly_observed_rows.append(
            {
                "cve_id": cve_id,
                "first_reported_date": all_dates[0].isoformat(),
                "latest_reported_date": latest_cve_date.isoformat(),
                "window_report_dates": len(window_dates),
                "latest_report_url": _cve_report_url(
                    cve_id, latest_cve_date, as_of, root
                ),
            }
        )
    newly_observed_rows.sort(
        key=lambda row: (
            -date.fromisoformat(str(row["first_reported_date"])).toordinal(),
            -int(row["window_report_dates"]),
            str(row["cve_id"]),
        )
    )
    newly_observed_cves = newly_observed_rows[:newly_observed_limit]

    return {
        "schema_version": TRENDS_SCHEMA_VERSION,
        "as_of_report_date": as_of.isoformat(),
        "generated_at": _utc_timestamp(current.generated_at),
        "window_days": window_days,
        "corpus_report_dates": len(corpus),
        "earliest_report_date": earliest_date.isoformat(),
        "latest_report_date": latest_date.isoformat(),
        "epistemic_disclosure": EPISTEMIC_DISCLOSURE,
        "current_window": {
            "start_date": current_start.isoformat(),
            "end_date": current_end.isoformat(),
            "report_date_count": len(current_present),
            "missing_date_count": len(current_missing),
            "missing_dates": current_missing,
            "distinct_cve_count": current_distinct_count,
            "distinct_cves_per_report_date": current_distinct_rate,
            "mean_cves_per_report_date": current_mean_rate,
            "recurring_cve_count": recurring_cve_count,
            "newly_observed_cve_count": newly_observed_count,
            "unmeasured_reason": current_unmeasured_reason,
        },
        "prior_window_comparison": {
            "start_date": prior_start.isoformat(),
            "end_date": prior_end.isoformat(),
            "report_date_count": prior_report_count,
            "missing_date_count": len(prior_missing),
            "missing_dates": prior_missing,
            "current_window_missing_date_count": len(current_missing),
            "distinct_cve_count": prior_distinct_count,
            "distinct_cves_per_report_date": prior_distinct_rate,
            "mean_cves_per_report_date": prior_mean_rate,
            "comparison_state": comparison_state,
            "unmeasured_reason": prior_unmeasured_reason,
            "distinct_cve_delta": distinct_cve_delta,
            "distinct_cves_per_report_date_delta": distinct_rate_delta,
            "mean_cves_per_report_date_delta": mean_rate_delta,
        },
        "recurring_cves": recurring_cves,
        "newly_observed_cves": newly_observed_cves,
    }
