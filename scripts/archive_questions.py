#!/usr/bin/env python3
"""Answer questions about past reports from git history already on this machine.

Reads published reports, SentryDigest's signal file and its dated issues. It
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

from src.core.archive_months import (  # noqa: E402
    MINIMUM_REPORT_DATES,
    Month,
    MonthStatus,
    findings_split,
    most_reported,
    new_to_archive,
    read_dated_issues,
    read_dated_reports,
    rose,
    top_techniques,
)
from src.core.archive_records import (  # noqa: E402
    CONFIRMATION_SOURCE,
    EarlyRecord,
    EarlyResult,
    ReportHistory,
    SignalHistory,
    early_records,
    read_reports,
    read_signals,
)
from src.core.published_files import ArchiveRecordError  # noqa: E402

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

STATUS_MEANINGS = {
    MonthStatus.INSUFFICIENT_COVERAGE.value: (
        f"a comparison needs {MINIMUM_REPORT_DATES} report dates in each month, "
        "and a single month needs one"
    ),
    MonthStatus.PARTIAL_MONTH.value: (
        "the month had not finished at the last date read, so it is not compared "
        "and its own counts are only so far"
    ),
    MonthStatus.REPORT_FORMAT_CHANGED.value: (
        "the two months use different report formats, which differ in how often a "
        "finding lists its CVEs"
    ),
    MonthStatus.SOURCE_MIX_CHANGED.value: (
        "the two months had different sources, so article counts use only the "
        "sources present in both"
    ),
    MonthStatus.NO_TECHNIQUE_FIELD.value: (
        "no technique field exists in the reports; words in free text are not counted"
    ),
}
DATED_REPORTS_NOTE = (
    "Reads the dated reports, which keep only the last report of each day. CVEs "
    "dropped by a later report that day are not counted."
)
ARTICLES_NOTE = (
    "Digest articles are distinct article IDs whose title or summary names the CVE."
)
MONTH_NOTES = {
    "most-reported": (DATED_REPORTS_NOTE, ARTICLES_NOTE),
    "rose": (
        DATED_REPORTS_NOTE,
        "Share means the part of a month's report dates that list the CVE. Article "
        "counts do not affect the order.",
        ARTICLES_NOTE,
    ),
    "new": (
        "Reads every published report run, not only the last of each day.",
        "New means first listed by a finding in this archive. It does not mean new "
        "in the world.",
    ),
    "split": (
        DATED_REPORTS_NOTE,
        "Findings have no identity across dates, so one repeated on a later date "
        "counts again.",
    ),
    "top-techniques": (),
}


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
        f"Reports: {reports['ref']} at {reports['commit']}\n"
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
        f"Signals: {signals['ref']} at {signals['commit']}\n"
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


def _print_status(status: list[str], indent: str = "") -> None:
    print(f"{indent}Status: {', '.join(status)}")
    for value in status:
        if value in STATUS_MEANINGS:
            print(f"{indent}  {value}: {STATUS_MEANINGS[value]}")


def _print_dates(label: str, dates: list[str], missing: int | None = None) -> None:
    covered = f", {dates[0]} to {dates[-1]}" if dates else ""
    gaps = "" if missing is None else f"; {missing} days without one"
    print(f"  {len(dates)} {label}{covered}{gaps}")


def _print_unreadable(names: list[str]) -> None:
    if names:
        print(f"  Warning: unreadable and not counted: {', '.join(names)}")


def _print_coverage(answer: dict[str, Any]) -> None:
    """What was read and what was left out, for each month."""
    for month in answer.get("reports", []):
        print(f"Reports in {month['month']}: {', '.join(month['status'])}")
        _print_dates(
            "report dates", month["report_dates"], month["days_without_report"]
        )
        formats = ", ".join(map(str, month["report_formats"])) or "none"
        print(
            f"  {month['distinct_cves']} distinct CVEs in {month['findings']} findings; "
            f"{month['findings_without_cve']} findings list no CVE; "
            f"report format {formats}"
        )
        _print_unreadable(month["unreadable_paths"])
    for month in answer.get("digest", []):
        print(f"Digest in {month['month']}: {', '.join(month['status'])}")
        _print_dates("issue dates", month["issue_dates"])
        print(
            f"  {month['distinct_articles']} distinct articles from "
            f"{len(month['sources'])} sources"
        )
        _print_unreadable(month["unreadable_paths"])


def _print_run_history(answer: dict[str, Any]) -> None:
    _print_dates("report dates", answer["report_dates"], answer["days_without_report"])
    print(
        f"  {answer['versions_read']} published versions read since "
        f"{answer['archive_start']}; {answer['older_format_versions_not_read']} "
        "earlier versions use an older format and are not read"
    )
    _print_unreadable(answer["unreadable_commits"])
    if answer["archive_start"] in answer["report_dates"]:
        print("  The archive began in this month, so every CVE in it counts as new")


def _print_most_reported(answer: dict[str, Any], top: int) -> None:
    total = len(answer["reports"][0]["report_dates"])
    for row in answer["cves"][:top]:
        print(
            f"{row['cve_id']:<18}{len(row['report_dates']):>3} of {total} report dates"
            f"   digest articles: {row['digest_articles']}"
        )


def _print_rose(answer: dict[str, Any], top: int) -> None:
    comparison = answer["digest_comparison"]
    print("Digest article counts")
    _print_status(comparison["status"], "  ")
    for label, key in (("compared", "compared"), ("left out", "left_out")):
        sources = ", ".join(comparison[f"sources_{key}"]) or "none"
        print(f"  Sources {label}: {sources}")
    print()
    totals = [len(month["report_dates"]) for month in answer["reports"]]
    for row in answer["cves"][:top]:
        print(
            f"{row['cve_id']:<18}{row['share']:>6.1%} from {row['share_against']:>6.1%}"
            f"   ({row['report_dates']} of {totals[0]}, "
            f"was {row['report_dates_against']} of {totals[1]})"
            f"   digest articles: {row['digest_articles']}, "
            f"was {row['digest_articles_against']}"
        )


def _print_new(answer: dict[str, Any]) -> None:
    by_date: dict[str, list[str]] = {}
    for row in answer["cves"]:
        by_date.setdefault(row["first_reported_at"][:10], []).append(row["cve_id"])
    print(f"{len(answer['cves'])} CVEs new to the archive, by first report date")
    for day, cve_ids in by_date.items():
        print(f"{day}  {', '.join(cve_ids)}")


def _print_split(answer: dict[str, Any]) -> None:
    for name, counts in answer["findings"].items():
        print(name.replace("_", " "))
        for value, count in counts.items():
            print(f"  {value:<14}{count:>5}")


def _print_month(question: str, answer: dict[str, Any], top: int) -> None:
    print(answer["question"])
    _print_status(answer["status"])
    for name, source in answer["read"].items():
        print(f"{name.capitalize()}: {source['ref']} at {source['commit']}")
    if not answer["read"]:
        print("Nothing was read")
    if question == "new":
        _print_run_history(answer)
    _print_coverage(answer)
    print()
    if question == "split" and "findings" in answer:
        _print_split(answer)
    elif question == "new" and "cves" in answer:
        _print_new(answer)
    elif "cves" in answer:
        (_print_rose if question == "rose" else _print_most_reported)(answer, top)
        if len(answer["cves"]) > top:
            print(f"{len(answer['cves']) - top} more not shown; use --top or --json")
        elif not answer["cves"]:
            print("No CVE qualifies")
    else:
        print("No counts are given for this question")
    if MONTH_NOTES[question]:
        print()
    for note in MONTH_NOTES[question]:
        print(note)


def _early(args: argparse.Namespace) -> None:
    reports = read_reports(args.report_repo, args.report_ref)
    signals = read_signals(args.digest_repo, args.digest_ref)
    records = early_records(reports, signals, args.since)
    answer = _early_summary(reports, signals, records, args.since)
    answer["reports"]["ref"] = args.report_ref
    answer["signals"]["ref"] = args.digest_ref
    if args.json:
        print(json.dumps(answer, indent=2))
    else:
        _print_early(answer)


def _month_answer(args: argparse.Namespace) -> dict[str, Any]:
    if args.question == "top-techniques":
        return {**top_techniques(), "read": {}}
    read = {}
    if args.question == "new":
        history = read_reports(args.report_repo, args.report_ref)
        answer, commit = new_to_archive(history, args.month), history.commit
    else:
        months = [args.month] + ([args.against] if args.question == "rose" else [])
        reports = read_dated_reports(args.report_repo, args.report_ref, *months)
        commit = reports.commit
        if args.question == "split":
            answer = findings_split(reports, args.month)
        else:
            digest = read_dated_issues(args.digest_repo, args.digest_ref, *months)
            read["digest"] = {"ref": args.digest_ref, "commit": digest.commit}
            answer = (rose if args.question == "rose" else most_reported)(
                reports, digest, *months
            )
    return {
        **answer,
        "read": {"reports": {"ref": args.report_ref, "commit": commit}, **read},
    }


def _month(args: argparse.Namespace) -> None:
    answer = _month_answer(args)
    if args.json:
        notes = list(MONTH_NOTES[args.question])
        print(json.dumps({**answer, "notes": notes}, indent=2))
    else:
        _print_month(args.question, answer, getattr(args, "top", 0))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    questions = parser.add_subparsers(dest="question", required=True)
    as_json = argparse.ArgumentParser(add_help=False)
    as_json.add_argument("--json", action="store_true", help="print every record")
    reports = argparse.ArgumentParser(add_help=False)
    reports.add_argument("--report-repo", type=Path, default=ROOT)
    reports.add_argument("--report-ref", default="origin/main")
    digest = argparse.ArgumentParser(add_help=False)
    digest.add_argument("--digest-repo", type=Path, required=True)
    digest.add_argument("--digest-ref", default="origin/main")
    month = argparse.ArgumentParser(add_help=False)
    month.add_argument("--month", type=Month.parse, required=True, metavar="YYYY-MM")
    ranked = argparse.ArgumentParser(add_help=False)
    ranked.add_argument("--top", type=int, default=10, help="rows to print")

    early = questions.add_parser(
        "early",
        parents=[reports, digest, as_json],
        help="compare first report dates with public exploitation listing dates",
    )
    early.add_argument("--since", type=date.fromisoformat, required=True)
    early.set_defaults(answer=_early)
    questions.add_parser(
        "most-reported",
        parents=[reports, digest, month, ranked, as_json],
        help="rank a month's CVEs by report dates",
    ).set_defaults(answer=_month)
    rising = questions.add_parser(
        "rose",
        parents=[reports, digest, month, ranked, as_json],
        help="compare shares of report dates between two months",
    )
    rising.add_argument("--against", type=Month.parse, required=True, metavar="YYYY-MM")
    rising.set_defaults(answer=_month)
    questions.add_parser(
        "new",
        parents=[reports, month, as_json],
        help="list CVEs a month's reports were the first to list",
    ).set_defaults(answer=_month)
    questions.add_parser(
        "split",
        parents=[reports, month, as_json],
        help="count a month's findings by their fixed labels",
    ).set_defaults(answer=_month)
    questions.add_parser(
        "top-techniques",
        parents=[as_json],
        help="say why techniques cannot be counted",
    ).set_defaults(answer=_month)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.question == "rose" and args.month == args.against:
        parser.error("--against must name another month")
    try:
        args.answer(args)
    except (ArchiveRecordError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
