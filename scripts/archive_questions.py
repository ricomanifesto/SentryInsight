#!/usr/bin/env python3
"""Answer questions about past reports from git history already on this machine.

Reads published versions of the report and of SentryDigest's signal file. It
writes nothing, fetches nothing and makes no network or model request.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.core.archive_records import (  # noqa: E402
    CONFIRMATION_SOURCE,
    ArchiveRecordError,
    EarlyRecord,
    EarlyResult,
    ReportHistory,
    SignalHistory,
    early_records,
    read_reports,
    read_signals,
)

RESULT_MEANINGS = {
    EarlyResult.REPORTED_FIRST: "reported at least one day before the listing",
    EarlyResult.SAME_DAY: "same UTC date; never counted as early",
    EarlyResult.CONFIRMED_FIRST: "listed first, reported on a later day",
    EarlyResult.CONFIRMED_BEFORE_ARCHIVE: "listed before the archive began",
    EarlyResult.NOT_CONFIRMED: "checked and not listed at its last check",
    EarlyResult.CONFIRMATION_UNKNOWN: "no signal file read here holds this CVE",
    EarlyResult.MISSED: "listed and carried by the signals, never in a finding",
    EarlyResult.SOURCE_UNAVAILABLE: "the list could not be checked",
}
CLAIMED_EXPLOITED = {"active", "observed"}
NOTES = (
    "Reported means a finding lists the CVE. A CVE named only in a report's "
    "source coverage list was not reported.",
    "Both histories are read as published at the time; a later correction does "
    "not change an earlier date.",
    "Confirmed means the date a CVE was added to the CISA Known Exploited "
    "Vulnerabilities list, as carried in SentryDigest's signals.",
    "A listed CVE that those signals never carried is not visible here, so "
    "missed is a lower bound.",
)


def _early_summary(
    reports: ReportHistory,
    signals: SignalHistory,
    records: tuple[EarlyRecord, ...],
    since: date,
) -> dict[str, Any]:
    rows = [record.to_dict() for record in records]
    counts = Counter(row["result"] for row in rows)
    early = [row for row in rows if row["result"] == EarlyResult.REPORTED_FIRST.value]
    in_period = [v for v in signals.versions if v.published_at.date() >= since]
    run_dates = {run.published_at.date() for run in reports.runs}
    through = max(
        reports.runs[-1].published_at.date(),
        signals.versions[-1].published_at.date(),
    )
    reported = {
        cve_id
        for run in reports.runs
        for finding in run.artifact.findings
        for cve_id in finding.cve_ids
    }
    return {
        "question": "early",
        "confirmation_source": CONFIRMATION_SOURCE,
        "period": {"since": since.isoformat(), "through": through.isoformat()},
        "reports": {
            "commit": reports.commit,
            "archive_start": min(run_dates).isoformat(),
            "last_published": max(run_dates).isoformat(),
            "versions_read": len(reports.runs),
            "older_format_versions_not_read": reports.older_format_versions,
            "unreadable_commits": list(reports.unreadable_commits),
            "dates_with_a_report_in_period": sum(day >= since for day in run_dates),
        },
        "signals": {
            "commit": signals.commit,
            "versions_read": len(in_period),
            "first_published": (
                in_period[0].published_at.date().isoformat() if in_period else None
            ),
            "last_published": (
                in_period[-1].published_at.date().isoformat() if in_period else None
            ),
            "unreadable_commits": list(signals.unreadable_commits),
        },
        "counts": {result.value: counts[result.value] for result in EarlyResult},
        "lead_days": sorted(row["lead_days"] for row in early),
        "reported_first_as_active_or_observed": sum(
            row["exploitation_status_at_first_report"] in CLAIMED_EXPLOITED
            for row in early
        ),
        "reported_only_before_period": len(
            reported - {record.cve_id for record in records}
        ),
        "notes": list(NOTES),
        "records": rows,
    }


def _print_early(answer: dict[str, Any]) -> None:
    period, reports, signals = answer["period"], answer["reports"], answer["signals"]
    counts, rows = answer["counts"], answer["records"]
    days = (
        date.fromisoformat(period["through"]) - date.fromisoformat(period["since"])
    ).days + 1
    print("How often a CVE was reported before it was publicly confirmed as exploited")
    print(f"Period: {period['since']} to {period['through']} (UTC)")
    print(
        f"Reports: {reports['commit']}\n"
        f"  {reports['versions_read']} published versions, "
        f"{reports['archive_start']} to {reports['last_published']}; "
        f"{reports['older_format_versions_not_read']} earlier versions use an "
        "older format and are not read"
    )
    print(
        f"  {reports['dates_with_a_report_in_period']} of {max(days, 0)} days in the "
        "period have a report"
    )
    print(
        f"Signals: {signals['commit']}\n"
        f"  {signals['versions_read']} published versions, "
        f"{signals['first_published'] or 'none'} to "
        f"{signals['last_published'] or 'none'}"
    )
    for name, source in (("report", reports), ("signal", signals)):
        if source["unreadable_commits"]:
            print(
                f"  Warning: unreadable {name} versions were skipped: "
                + ", ".join(source["unreadable_commits"])
            )
    print()
    for result, meaning in RESULT_MEANINGS.items():
        print(f"{result.value:<25}{counts[result.value]:>5}  {meaning}")
    print(f"{'total':<25}{len(rows):>5}")
    print(
        f"CVEs reported only before the period, not counted: "
        f"{answer['reported_only_before_period']}"
    )
    print()
    leads = ", ".join(str(lead) for lead in answer["lead_days"]) or "none"
    print(f"Lead days for reported_first: {leads}")
    print(
        f"  {answer['reported_first_as_active_or_observed']} of "
        f"{counts[EarlyResult.REPORTED_FIRST.value]} described exploitation as "
        "active or observed in that first report"
    )
    delays = sorted(
        -row["lead_days"]
        for row in rows
        if row["result"] == EarlyResult.CONFIRMED_FIRST.value
    )
    print(
        "Days behind for confirmed_first: "
        + (", ".join(str(delay) for delay in delays) or "none")
    )
    after_gap = [
        row
        for row in rows
        if row["lead_days"] is not None and row["days_without_report_before"]
    ]
    print("First reports that followed days without any report:")
    for row in after_gap:
        print(
            f"  {row['cve_id']}: first reported {row['first_reported_at'][:10]} after "
            f"{row['days_without_report_before']} without one ({row['result']})"
        )
    if not after_gap:
        print("  none")
    print()
    for note in answer["notes"]:
        print(note)


def _early(args: argparse.Namespace) -> None:
    reports = read_reports(args.report_repo, args.report_ref)
    signals = read_signals(args.digest_repo, args.digest_ref)
    records = early_records(reports, signals, args.since)
    answer = _early_summary(reports, signals, records, args.since)
    if args.json:
        print(json.dumps(answer, indent=2))
    else:
        _print_early(answer)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    questions = parser.add_subparsers(dest="question", required=True)
    early = questions.add_parser(
        "early",
        help="compare first report dates with public exploitation listing dates",
    )
    early.add_argument("--digest-repo", type=Path, required=True)
    early.add_argument("--since", type=date.fromisoformat, required=True)
    early.add_argument("--digest-ref", default="origin/main")
    early.add_argument("--report-repo", type=Path, default=ROOT)
    early.add_argument("--report-ref", default="origin/main")
    early.add_argument("--json", action="store_true", help="print every record")
    early.set_defaults(answer=_early)
    args = parser.parse_args(argv)
    try:
        args.answer(args)
    except (ArchiveRecordError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
