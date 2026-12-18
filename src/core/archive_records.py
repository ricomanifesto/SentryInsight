"""Records built from what was published at the time, read from git history.

The dated archive keeps only the last report of each day, and the signal file
is overwritten on every run. The committed versions of both files are the only
complete record of what a reader could have seen, so every date here comes from
them. Nothing is fetched, checked out or written.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from .exploitation_signals import (
    ExploitationSignalsError,
    ExploitationSignalsSnapshot,
    parse_exploitation_signals,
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


class ArchiveRecordError(ValueError):
    """Raised when published history cannot support an answer."""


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
class PublishedVersion:
    """One committed version of a published file."""

    commit: str
    published_at: datetime
    text: str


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
class _FirstReport:
    run: ReportRun
    exploitation_status: ExploitationStatus
    days_without_report_before: int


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
    first_report: _FirstReport | None
    confirmation: _Confirmation | None

    def to_dict(self) -> dict[str, Any]:
        report, check = self.first_report, self.confirmation
        listed_on = check.listed_on if check else None
        return {
            "cve_id": self.cve_id,
            "first_reported_at": (
                report.run.published_at.strftime("%Y-%m-%dT%H:%M:%SZ")
                if report
                else None
            ),
            "first_reported_commit": report.run.commit if report else None,
            "exploitation_status_at_first_report": (
                report.exploitation_status.value if report else None
            ),
            "days_without_report_before": (
                report.days_without_report_before if report else None
            ),
            "confirmation_source": CONFIRMATION_SOURCE,
            "confirmed_on": listed_on.isoformat() if listed_on else None,
            "confirmation_checked_at": check.checked_at if check else None,
            "confirmation_commit": check.commit if check else None,
            "result": self.result.value,
            "lead_days": self.lead_days,
        }


def _git_environment() -> dict[str, str]:
    # Inherited GIT_* values could point at another repository. A missing
    # object must be an error, never a reason for git to contact a remote.
    inherited = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return {**inherited, "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0"}


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=_git_environment(),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ArchiveRecordError(f"git could not read {repo}: {result.stderr.strip()}")
    return result.stdout.strip()


def resolve_commit(repo: Path, ref: str) -> str:
    """Resolve a local ref in a complete clone, refusing a shallow one."""
    if _git(repo, "rev-parse", "--is-shallow-repository") != "false":
        raise ArchiveRecordError(
            f"{repo} is a shallow clone, so first dates would be wrong"
        )
    return _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")


def published_versions(
    repo: Path, commit: str, path: str
) -> Iterator[PublishedVersion]:
    """Yield each version of ``path`` the branch held, oldest first.

    Only first parents count: a version on a side branch was never published.
    The commit time is the publication time. Unlike a timestamp inside the
    file, it stays correct when a later edit adds a CVE to an existing report.
    """
    listing = _git(
        repo,
        "rev-list",
        "--first-parent",
        "--reverse",
        "--timestamp",
        commit,
        "--",
        path,
    )
    with subprocess.Popen(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        env=_git_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as reader:
        assert reader.stdin is not None and reader.stdout is not None
        for line in listing.splitlines():
            timestamp, version = line.split()
            reader.stdin.write(f"{version}:{path}\n".encode())
            reader.stdin.flush()
            header = reader.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                if _git(repo, "ls-tree", version, "--", path):
                    raise ArchiveRecordError(
                        f"{repo} does not hold {path} at {version} locally"
                    )
                continue  # This commit deleted the file.
            content = reader.stdout.read(int(header[2]))
            reader.stdout.read(1)
            yield PublishedVersion(
                commit=version,
                published_at=datetime.fromtimestamp(int(timestamp), timezone.utc),
                text=content.decode("utf-8", errors="replace"),
            )


def read_reports(repo: Path, ref: str) -> ReportHistory:
    """Read every published report version that the artifact parser accepts."""
    commit = resolve_commit(repo, ref)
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
        runs.append(ReportRun(version.commit, version.published_at, artifact))
    if not runs:
        raise ArchiveRecordError(f"{repo} has no readable {REPORT_PATH} at {commit}")
    return ReportHistory(commit, tuple(runs), older_format, tuple(unreadable))


def read_signals(repo: Path, ref: str) -> SignalHistory:
    """Read every published version of the SentryDigest signal file."""
    commit = resolve_commit(repo, ref)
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


def _first_reports(runs: tuple[ReportRun, ...]) -> dict[str, _FirstReport]:
    first: dict[str, _FirstReport] = {}
    previous: date | None = None
    for run in runs:
        today = run.published_at.date()
        gap = max((today - previous).days - 1, 0) if previous else 0
        for finding in run.artifact.findings:
            for cve_id in finding.cve_ids:
                # As on the report page, the first finding listing a CVE owns it.
                first.setdefault(
                    cve_id, _FirstReport(run, finding.exploitation_status, gap)
                )
        previous = today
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
    report: _FirstReport | None,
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
    first = _first_reports(reports.runs)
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
