"""Monthly counts over the dated reports and the dated SentryDigest issues.

A CVE counts once per report date and an article counts once per article ID,
however many findings or issues repeat them. Where a count would mislead, the
answer is one of the named limits instead of a number or a blank.
"""

from __future__ import annotations

import json
import re
from calendar import monthrange
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import Any

from .archive_records import REPORT_PATH, ReportHistory, first_reports
from .cve import extract_cve_ids
from .published_files import (
    ArchiveRecordError,
    list_files,
    read_files,
    resolve_commit,
)
from .report_artifact import (
    Action,
    ExploitationStatus,
    ReportArtifact,
    ReportArtifactError,
    Severity,
    parse_report_artifact,
)

MINIMUM_REPORT_DATES = 15
ARCHIVED_REPORT = re.compile(r"reports/(\d{4}-\d{2}-\d{2})\.md")
ARCHIVED_ISSUE = re.compile(r"archive/(\d{4}-\d{2}-\d{2})/index\.json")


class MonthStatus(str, Enum):
    ANSWERED = "answered"
    INSUFFICIENT_COVERAGE = "insufficient_coverage"
    PARTIAL_MONTH = "partial_month"
    REPORT_FORMAT_CHANGED = "report_format_changed"
    SOURCE_MIX_CHANGED = "source_mix_changed"
    NO_TECHNIQUE_FIELD = "no_technique_field"


@dataclass(frozen=True)
class Month:
    first: date

    @classmethod
    def parse(cls, value: str) -> Month:
        return cls(datetime.strptime(value, "%Y-%m").date())

    @property
    def last(self) -> date:
        return self.first.replace(day=monthrange(self.first.year, self.first.month)[1])

    def __contains__(self, day: date) -> bool:
        return self.first <= day <= self.last

    def __str__(self) -> str:
        return self.first.strftime("%Y-%m")


@dataclass(frozen=True)
class DatedReports:
    """The last report of each day in the months read."""

    commit: str
    first_published: date
    last_published: date
    reports: dict[date, ReportArtifact]
    unreadable_paths: tuple[str, ...]


@dataclass(frozen=True)
class Article:
    article_id: str
    source: str
    cve_ids: frozenset[str]


@dataclass(frozen=True)
class DatedIssues:
    """The SentryDigest issue of each day in the months read."""

    commit: str
    last_published: date
    issues: dict[date, tuple[Article, ...]]
    unreadable_paths: tuple[str, ...]


def _dated_paths(
    repo: Path, commit: str, directory: str, pattern: re.Pattern[str]
) -> dict[date, str]:
    matches = (pattern.fullmatch(path) for path in list_files(repo, commit, directory))
    return {date.fromisoformat(match[1]): match[0] for match in matches if match}


def _in_any(day: date, months: tuple[Month, ...]) -> bool:
    return any(day in month for month in months)


def read_dated_reports(repo: Path, ref: str, *months: Month) -> DatedReports:
    """Read the archived reports of these months, plus the current report."""
    commit = resolve_commit(repo, ref)
    paths = _dated_paths(repo, commit, "reports/", ARCHIVED_REPORT)
    days = {path: day for day, path in paths.items() if _in_any(day, months)}
    reports: dict[date, ReportArtifact] = {}
    unreadable: list[str] = []
    published = set(paths)
    # The current report is read last, so it stands for its own date.
    for path, text in read_files(repo, commit, [*days, REPORT_PATH]):
        try:
            artifact = parse_report_artifact(text)
        except ReportArtifactError:
            unreadable.append(path)
            continue
        day = days.get(path, artifact.report_date)
        published.add(day)
        if _in_any(day, months):
            # The questions use findings, so the text of each report is released.
            reports[day] = replace(artifact, body="", source="")
    if not published:
        raise ArchiveRecordError(f"{repo} has no dated reports at {commit}")
    return DatedReports(
        commit, min(published), max(published), reports, tuple(unreadable)
    )


def _articles(text: str) -> tuple[Article, ...]:
    return tuple(
        Article(
            row["id"],
            row["source"],
            frozenset(extract_cve_ids(f"{row['title']} {row.get('summary') or ''}")),
        )
        for row in json.loads(text)["articles"]
    )


def read_dated_issues(repo: Path, ref: str, *months: Month) -> DatedIssues:
    """Read the archived SentryDigest issues of these months."""
    commit = resolve_commit(repo, ref)
    paths = _dated_paths(repo, commit, "archive/", ARCHIVED_ISSUE)
    if not paths:
        raise ArchiveRecordError(f"{repo} has no dated issues at {commit}")
    days = {path: day for day, path in paths.items() if _in_any(day, months)}
    issues: dict[date, tuple[Article, ...]] = {}
    unreadable: list[str] = []
    for path, text in read_files(repo, commit, days):
        try:
            issues[days[path]] = _articles(text)
        except (AttributeError, KeyError, TypeError, ValueError):
            unreadable.append(path)
    return DatedIssues(commit, max(paths), issues, tuple(unreadable))


def _month_status(dates: int, month: Month, last_published: date) -> list[MonthStatus]:
    """Limits on one month by itself. A running month is judged by what was read."""
    status = []
    if not dates:
        status.append(MonthStatus.INSUFFICIENT_COVERAGE)
    if last_published < month.last:
        status.append(MonthStatus.PARTIAL_MONTH)
    return status


def _values(status: list[MonthStatus]) -> list[str]:
    return [item.value for item in status or [MonthStatus.ANSWERED]]


def _days_read(month: Month, first_published: date, last_published: date) -> int:
    start = max(month.first, first_published)
    return max((min(month.last, last_published) - start).days + 1, 0)


def _month_reports(reports: DatedReports, month: Month) -> dict[date, ReportArtifact]:
    return {
        day: reports.reports[day] for day in sorted(reports.reports) if day in month
    }


def _report_dates_by_cve(reports: DatedReports, month: Month) -> dict[str, list[str]]:
    dates: dict[str, list[str]] = {}
    for day, artifact in _month_reports(reports, month).items():
        for cve_id in {cve for item in artifact.findings for cve in item.cve_ids}:
            dates.setdefault(cve_id, []).append(day.isoformat())
    return dates


def report_coverage(reports: DatedReports, month: Month) -> dict[str, Any]:
    """What one month of dated reports holds, and what its counts leave out."""
    chosen = _month_reports(reports, month)
    findings = [item for artifact in chosen.values() for item in artifact.findings]
    days = _days_read(month, reports.first_published, reports.last_published)
    return {
        "month": str(month),
        "status": _values(_month_status(len(chosen), month, reports.last_published)),
        "report_dates": [day.isoformat() for day in chosen],
        "days_without_report": days - len(chosen),
        "report_formats": sorted({item.schema_version for item in chosen.values()}),
        "distinct_cves": len({cve for item in findings for cve in item.cve_ids}),
        "findings": len(findings),
        "findings_without_cve": sum(not item.cve_ids for item in findings),
        "unreadable_paths": [
            path
            for path in reports.unreadable_paths
            if str(month) in path or path == REPORT_PATH
        ],
    }


def _month_articles(digest: DatedIssues, month: Month) -> list[Article]:
    return [
        article
        for day, articles in digest.issues.items()
        if day in month
        for article in articles
    ]


def digest_coverage(digest: DatedIssues, month: Month) -> dict[str, Any]:
    articles = _month_articles(digest, month)
    dates = sorted(day.isoformat() for day in digest.issues if day in month)
    return {
        "month": str(month),
        "status": _values(_month_status(len(dates), month, digest.last_published)),
        "issue_dates": dates,
        "distinct_articles": len({article.article_id for article in articles}),
        "sources": sorted({article.source for article in articles}),
        "unreadable_paths": [
            path for path in digest.unreadable_paths if str(month) in path
        ],
    }


def _articles_by_cve(
    digest: DatedIssues, month: Month, sources: set[str] | None = None
) -> Counter[str]:
    named = {
        (cve_id, article.article_id)
        for article in _month_articles(digest, month)
        if sources is None or article.source in sources
        for cve_id in article.cve_ids
    }
    return Counter(cve_id for cve_id, _ in named)


def most_reported(
    reports: DatedReports, digest: DatedIssues, month: Month
) -> dict[str, Any]:
    """Rank a month's CVEs by the number of report dates that list them."""
    coverage, issues = report_coverage(reports, month), digest_coverage(digest, month)
    answer: dict[str, Any] = {
        "question": f"Which CVEs were reported most in {month}?",
        "status": coverage["status"],
        "reports": [coverage],
        "digest": [issues],
    }
    if not coverage["report_dates"]:
        return answer
    articles = _articles_by_cve(digest, month)
    no_issues = MonthStatus.INSUFFICIENT_COVERAGE.value
    ranked = sorted(
        _report_dates_by_cve(reports, month).items(),
        key=lambda item: (-len(item[1]), item[0]),
    )
    answer["cves"] = [
        {
            "cve_id": cve_id,
            "report_dates": dates,
            "digest_articles": (
                articles[cve_id] if issues["issue_dates"] else no_issues
            ),
        }
        for cve_id, dates in ranked
    ]
    return answer


def _digest_comparison(
    digest: DatedIssues, month: Month, against: Month
) -> dict[str, Any]:
    """Decide which sources both months share, or why counts cannot be compared."""
    months = [digest_coverage(digest, item) for item in (month, against)]
    blocked = [
        limit.value
        for limit in (MonthStatus.INSUFFICIENT_COVERAGE, MonthStatus.PARTIAL_MONTH)
        if any(limit.value in item["status"] for item in months)
    ]
    current, earlier = (set(item["sources"]) for item in months)
    shared = current & earlier
    status = blocked or _values(
        [MonthStatus.SOURCE_MIX_CHANGED] if current != earlier else []
    )
    return {
        "status": status,
        "months": months,
        "sources_compared": sorted(shared) if not blocked else [],
        "sources_left_out": sorted(current ^ earlier) if not blocked else [],
    }


def rose(
    reports: DatedReports, digest: DatedIssues, month: Month, against: Month
) -> dict[str, Any]:
    """List CVEs on a larger share of one month's report dates than another's."""
    coverage = [report_coverage(reports, item) for item in (month, against)]
    # Formats differ in how often a finding lists its CVEs, which moves shares.
    # A month without reports has no format; its coverage already refuses it.
    formats = [item["report_formats"] for item in coverage]
    refusals = [
        limit
        for limit, refused in (
            (
                MonthStatus.INSUFFICIENT_COVERAGE,
                any(len(m["report_dates"]) < MINIMUM_REPORT_DATES for m in coverage),
            ),
            (
                MonthStatus.PARTIAL_MONTH,
                any(MonthStatus.PARTIAL_MONTH.value in m["status"] for m in coverage),
            ),
            (
                MonthStatus.REPORT_FORMAT_CHANGED,
                all(formats) and formats[0] != formats[1],
            ),
        )
        if refused
    ]
    comparison = _digest_comparison(digest, month, against)
    answer: dict[str, Any] = {
        "question": f"Which CVEs rose in {month} against {against}?",
        "status": _values(refusals),
        "reports": coverage,
        "digest": comparison["months"],
    }
    if refusals:
        return answer
    del comparison["months"]
    answer["digest_comparison"] = comparison
    shared = set(comparison["sources_compared"])
    digest_counts = [_articles_by_cve(digest, m, shared) for m in (month, against)]
    current, earlier = (_report_dates_by_cve(reports, m) for m in (month, against))
    totals = [len(item["report_dates"]) for item in coverage]
    rows: list[dict[str, Any]] = []
    for cve_id, dates in current.items():
        counts = [len(dates), len(earlier.get(cve_id, []))]
        share, share_against = (Fraction(n, total) for n, total in zip(counts, totals))
        if share <= share_against:
            continue
        # Without one shared source there is no count, only the reason.
        articles = [
            counter[cve_id] if shared else comparison["status"][0]
            for counter in digest_counts
        ]
        rows.append(
            {
                "cve_id": cve_id,
                "report_dates": counts[0],
                "report_dates_against": counts[1],
                "share": round(float(share), 4),
                "share_against": round(float(share_against), 4),
                "rise": round(float(share - share_against), 4),
                "digest_articles": articles[0],
                "digest_articles_against": articles[1],
            }
        )
    answer["cves"] = sorted(rows, key=lambda row: (-row["rise"], row["cve_id"]))
    return answer


def new_to_archive(history: ReportHistory, month: Month) -> dict[str, Any]:
    """List CVEs whose first published report in the whole archive is this month."""
    days = {run.published_at.date() for run in history.runs}
    dates = sorted(day for day in days if day in month)
    status = _month_status(len(dates), month, max(days))
    answer: dict[str, Any] = {
        "question": f"Which CVEs were new to the archive in {month}?",
        "status": _values(status),
        "report_dates": [day.isoformat() for day in dates],
        "days_without_report": _days_read(month, min(days), max(days)) - len(dates),
        "archive_start": min(days).isoformat(),
        "versions_read": len(history.runs),
        "older_format_versions_not_read": history.older_format_versions,
        "unreadable_commits": list(history.unreadable_commits),
    }
    if dates:
        answer["cves"] = [
            {"cve_id": cve_id, **report.to_dict()}
            for cve_id, report in first_reports(history.runs).items()
            if report.run.published_at.date() in month
        ]
    return answer


def findings_split(reports: DatedReports, month: Month) -> dict[str, Any]:
    """Count a month's findings by each fixed value of the three labels."""
    coverage = report_coverage(reports, month)
    answer: dict[str, Any] = {
        "question": (
            f"How did findings in {month} split by severity, exploitation status "
            "and action?"
        ),
        "status": coverage["status"],
        "reports": [coverage],
    }
    if not coverage["report_dates"]:
        return answer
    findings = [
        finding
        for artifact in _month_reports(reports, month).values()
        for finding in artifact.findings
    ]
    # Each label has its own tally: two labels share the value "unknown".
    answer["findings"] = {
        name: {
            value.value: sum(getattr(finding, name) is value for finding in findings)
            for value in values
        }
        for name, values in (
            ("severity", Severity),
            ("exploitation_status", ExploitationStatus),
            ("action", Action),
        )
    }
    return answer


def top_techniques() -> dict[str, Any]:
    """Refuse: techniques appear only in free text, which is never counted."""
    return {
        "question": "Which techniques were reported most?",
        "status": [MonthStatus.NO_TECHNIQUE_FIELD.value],
    }
