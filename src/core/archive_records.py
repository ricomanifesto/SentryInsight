"""Records built from what was published at the time, read from git history.

The dated archive keeps only the last report of each day, and the signal file
is overwritten on every run. The committed versions of both files are the only
complete record of what a reader could have seen, so every date here comes from
them. Nothing is fetched, checked out or written.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from .exploitation_signals import (
    ExploitationSignalsError,
    ExploitationSignalsSnapshot,
    parse_exploitation_signals,
)
from .published_files import (
    ArchiveRecordError,
    published_versions,
    resolve_history,
)
from .report_artifact import (
    ExploitationStatus,
    ReportArtifact,
    ReportArtifactError,
    parse_report_artifact,
)

REPORT_PATH = "index.md"
SIGNALS_PATH = "cve-signals.json"
CONFIRMATION_SOURCE = "cisa_kev"
FIRST_REPORT_FIELDS = (
    "first_reported_at",
    "first_reported_commit",
    "exploitation_status_at_first_report",
    "days_without_report_before",
)


class EarlyResult(str, Enum):
    REPORTED_FIRST = "reported_first"
    SAME_DAY = "same_day"
    CONFIRMED_FIRST = "confirmed_first"
    CONFIRMED_BEFORE_ARCHIVE = "confirmed_before_archive"
    NOT_CONFIRMED = "not_confirmed"
    CONFIRMATION_UNKNOWN = "confirmation_unknown"
    MISSED = "missed"
    SOURCE_UNAVAILABLE = "source_unavailable"


@dataclass(frozen=True)
class ReportRun:
    commit: str
    published_at: datetime
    artifact: ReportArtifact


@dataclass(frozen=True)
class ReportHistory:
    commit: str
    runs: tuple[ReportRun, ...]
    older_format_versions: int
    unreadable_commits: tuple[str, ...]


@dataclass(frozen=True)
class SignalVersion:
    commit: str
    published_at: datetime
    snapshot: ExploitationSignalsSnapshot


@dataclass(frozen=True)
class SignalHistory:
    commit: str
    versions: tuple[SignalVersion, ...]
    unreadable_commits: tuple[str, ...]


@dataclass(frozen=True)
class FirstReport:
    run: ReportRun
    exploitation_status: ExploitationStatus
    days_without_report_before: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "first_reported_at": self.run.published_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "first_reported_commit": self.run.commit,
            "exploitation_status_at_first_report": self.exploitation_status.value,
            "days_without_report_before": self.days_without_report_before,
        }


@dataclass(frozen=True)
class _Confirmation:
    """The check that decides a CVE: its first listing, else its last answer."""

    commit: str
    checked_at: str | None
    listed_on: date | None
    answered: bool


@dataclass(frozen=True)
class EarlyRecord:
    cve_id: str
    result: EarlyResult
    lead_days: int | None
    first_report: FirstReport | None
    confirmation: _Confirmation | None

    def to_dict(self) -> dict[str, Any]:
        report, check = self.first_report, self.confirmation
        listed_on = check.listed_on if check else None
        return {
            "cve_id": self.cve_id,
            **(report.to_dict() if report else dict.fromkeys(FIRST_REPORT_FIELDS)),
            "confirmation_source": CONFIRMATION_SOURCE,
            "confirmed_on": listed_on.isoformat() if listed_on else None,
            "confirmation_checked_at": check.checked_at if check else None,
            "confirmation_commit": check.commit if check else None,
            "result": self.result.value,
            "lead_days": self.lead_days,
        }


def read_reports(repo: Path, ref: str) -> ReportHistory:
    """Read every published report version that the artifact parser accepts."""
    commit = resolve_history(repo, ref)
    runs: list[ReportRun] = []
    older_format = 0
    unreadable: list[str] = []
    for version in published_versions(repo, commit, REPORT_PATH):
        try:
            artifact = parse_report_artifact(version.text)
        except ReportArtifactError:
            if runs:
                unreadable.append(version.commit)
            else:
                older_format += 1
            continue
        # Questions use the findings. Keeping the text would hold every version.
        artifact = replace(artifact, body="", source="")
        runs.append(ReportRun(version.commit, version.published_at, artifact))
    if not runs:
        raise ArchiveRecordError(f"{repo} has no readable {REPORT_PATH} at {commit}")
    return ReportHistory(commit, tuple(runs), older_format, tuple(unreadable))


def read_signals(repo: Path, ref: str) -> SignalHistory:
    """Read every published version of the SentryDigest signal file."""
    commit = resolve_history(repo, ref)
    versions: list[SignalVersion] = []
    unreadable: list[str] = []
    for version in published_versions(repo, commit, SIGNALS_PATH):
        try:
            snapshot = parse_exploitation_signals(version.text)
        except ExploitationSignalsError:
            unreadable.append(version.commit)
            continue
        versions.append(SignalVersion(version.commit, version.published_at, snapshot))
    if not versions:
        raise ArchiveRecordError(f"{repo} has no readable {SIGNALS_PATH} at {commit}")
    return SignalHistory(commit, tuple(versions), tuple(unreadable))


def first_reports(runs: tuple[ReportRun, ...]) -> dict[str, FirstReport]:
    first: dict[str, FirstReport] = {}
    day: date | None = None
    gap = 0
    for run in runs:
        today = run.published_at.date()
        # The gap belongs to the report date, so every run that day carries it.
        if day is None or today > day:
            gap = (today - day).days - 1 if day else 0
            day = today
        for finding in run.artifact.findings:
            for cve_id in finding.cve_ids:
                # As on the report page, the first finding listing a CVE owns it.
                first.setdefault(
                    cve_id, FirstReport(run, finding.exploitation_status, gap)
                )
    return first


def _confirmations(versions: list[SignalVersion]) -> dict[str, _Confirmation]:
    """Keep each CVE's first listing, or its last answer if it was never listed.

    A CVE absent from a later version has only left the file's rolling window,
    so absence changes nothing.
    """
    found: dict[str, _Confirmation] = {}
    for version in versions:
        provider = version.snapshot.telemetry_providers[CONFIRMATION_SOURCE]
        for signal in version.snapshot.signals:
            known = found.get(signal.cve_id)
            if known and known.listed_on:
                continue
            listed_on = None
            if signal.cisa_kev.listed:
                if signal.cisa_kev.date_added is None:
                    raise ArchiveRecordError(
                        f"{signal.cve_id} is listed without a date at {version.commit}"
                    )
                listed_on = date.fromisoformat(signal.cisa_kev.date_added)
            answered = listed_on is not None or provider.status == "ok"
            if known and known.answered and not answered:
                continue
            found[signal.cve_id] = _Confirmation(
                version.commit, provider.checked_at, listed_on, answered
            )
    return found


def _classify(
    report: FirstReport | None,
    confirmation: _Confirmation | None,
    archive_start: date,
) -> tuple[EarlyResult, int | None]:
    if confirmation is None:
        return EarlyResult.CONFIRMATION_UNKNOWN, None
    if confirmation.listed_on is None:
        if confirmation.answered:
            return EarlyResult.NOT_CONFIRMED, None
        return EarlyResult.SOURCE_UNAVAILABLE, None
    if report is None:
        return EarlyResult.MISSED, None
    if confirmation.listed_on < archive_start:
        return EarlyResult.CONFIRMED_BEFORE_ARCHIVE, None
    lead = (confirmation.listed_on - report.run.published_at.date()).days
    if lead > 0:
        return EarlyResult.REPORTED_FIRST, lead
    # The list gives no time of day, so equal dates are never counted as early.
    if lead == 0:
        return EarlyResult.SAME_DAY, 0
    return EarlyResult.CONFIRMED_FIRST, lead


def early_records(
    reports: ReportHistory, signals: SignalHistory, since: date
) -> tuple[EarlyRecord, ...]:
    """Compare first report dates with confirmation dates, one record per CVE.

    A CVE belongs to the period when a report published since then lists it, or
    a signal file published since then carries it as confirmed. Its first report
    date is always taken from the whole archive.
    """
    archive_start = reports.runs[0].published_at.date()
    first = first_reports(reports.runs)
    confirmations = _confirmations(
        [item for item in signals.versions if item.published_at.date() >= since]
    )
    selected = {
        cve_id
        for run in reports.runs
        if run.published_at.date() >= since
        for finding in run.artifact.findings
        for cve_id in finding.cve_ids
    }
    selected.update(cve for cve, check in confirmations.items() if check.listed_on)
    records = []
    for cve_id in sorted(selected):
        report, confirmation = first.get(cve_id), confirmations.get(cve_id)
        result, lead_days = _classify(report, confirmation, archive_start)
        records.append(EarlyRecord(cve_id, result, lead_days, report, confirmation))
    return tuple(records)
