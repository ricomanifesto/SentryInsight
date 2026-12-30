#!/usr/bin/env python3
"""Build deterministic static SentryInsight report and archive pages."""

from __future__ import annotations

# ruff: noqa: E402

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, BinaryIO, TypedDict, cast

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from src.core.archive_trends import build_archive_trends
from src.core.public_site import emitted_origin, rewrite_public_urls
from src.core.report_artifact import (
    Action,
    ExploitationStatus,
    Finding,
    ReportArtifact,
    ReportingReference,
    Severity,
    parse_report_artifact,
)
from src.core.report_editions import edition_stem
from src.core.reporting import reporting_key
from src.core.reporting_connections import (
    ReportConnections,
    collect_report_connections,
)

# Explicit aliases retain the original import paths for consumers.
from src.core.report_rendering import (
    BADGE_DESCRIPTIONS as BADGE_DESCRIPTIONS,
    BADGE_LABELS,
    CANONICAL_AUTHOR_JSON_LD,
    CVE_TEXT_PATTERN as CVE_TEXT_PATTERN,
    LEGEND_HEADINGS as LEGEND_HEADINGS,
    NEWSLETTER_URL,
    PUBLIC_ROOT,
    SENTRYSEARCH_GENERATE_URL as SENTRYSEARCH_GENERATE_URL,
    SENTRYSEARCH_URL as SENTRYSEARCH_URL,
    STRUCTURED_FINDING_FIELD_PATTERN as STRUCTURED_FINDING_FIELD_PATTERN,
    SiteBuildError,
    TEMPLATE_IDS as TEMPLATE_IDS,
    TITLE_CVE_SUFFIX_PATTERN as TITLE_CVE_SUFFIX_PATTERN,
    _ConnectionsView,
    _HistoryView,
    _date_label,
    _display_title,
    _edition_label,
    _json_ld_script_payload,
    _literal_single_asterisks as _literal_single_asterisks,
    _reject_active_content,
    _render_markdown as _render_markdown,
    _render_report_page,
    _report_shape,
    _template,
    _timestamp,
    _triage_summary_html as _triage_summary_html,
    _vendor_link_labels as _vendor_link_labels,
)

LLMS_ARCHIVE_LIMIT = 10
SITE_CACHE_SCHEMA_VERSION = "site-build-v4"
SITE_CACHE_ENV_VAR = "SENTRYINSIGHT_SITE_CACHE_PATH"
DEFAULT_SITE_CACHE_PATH = REPO_ROOT / ".cache" / "site-build-v4.json"
# Every repository file that can change an archived page: each module the build
# loads and each data file those modules read. Templates are hashed by directory.
CACHE_CODE_DEPENDENCIES = (
    Path(__file__).resolve(),
    REPO_ROOT / "src" / "__init__.py",
    REPO_ROOT / "src" / "core" / "__init__.py",
    REPO_ROOT / "src" / "core" / "archive_trends.py",
    REPO_ROOT / "src" / "core" / "article_policy.py",
    REPO_ROOT / "src" / "core" / "article_prompt.py",
    REPO_ROOT / "src" / "core" / "cve.py",
    REPO_ROOT / "src" / "core" / "derivations.py",
    REPO_ROOT / "src" / "core" / "evidence_diagnostics.py",
    REPO_ROOT / "src" / "core" / "exploitation_statements.py",
    REPO_ROOT / "src" / "core" / "finding_evidence.py",
    REPO_ROOT / "src" / "core" / "finding_sanitization.py",
    REPO_ROOT / "src" / "core" / "heading_identity.py",
    REPO_ROOT / "src" / "core" / "markdown_code.py",
    REPO_ROOT / "src" / "core" / "public_site.py",
    REPO_ROOT / "src" / "core" / "report_artifact.py",
    REPO_ROOT / "src" / "core" / "report_editions.py",
    REPO_ROOT / "src" / "core" / "report_findings.py",
    REPO_ROOT / "src" / "core" / "report_rendering.py",
    REPO_ROOT / "src" / "core" / "report_validation.py",
    REPO_ROOT / "src" / "core" / "reporting.py",
    REPO_ROOT / "src" / "core" / "reporting_connections.py",
    REPO_ROOT / "src" / "core" / "source_coverage.py",
    REPO_ROOT / "src" / "core" / "source_review.py",
    REPO_ROOT / "src" / "core" / "version_grammar.py",
    REPO_ROOT / "src" / "core" / "version_references.py",
    REPO_ROOT / "src" / "core" / "version_state.py",
    REPO_ROOT / "src" / "services" / "__init__.py",
    REPO_ROOT / "src" / "services" / "article_content.py",
    REPO_ROOT / "src" / "services" / "source_tables.py",
    REPO_ROOT / "contracts" / "reporting-connections-v1.json",
)
# Installed distributions those modules load, directly or through one another.
CACHE_PACKAGES = (
    "html5lib",
    "idna",
    "markdown-it-py",
    "mdurl",
    "six",
    "webencodings",
)
OPTIONAL_CACHE_DEPENDENCIES = (REPO_ROOT / "publication" / "site.json",)


class ArchiveEntry(TypedDict):
    report_date: str
    generated_at: str
    html_path: str
    markdown_path: str
    finding_count: int
    cve_count: int
    markdown_sha256: str


class ArchiveConflictError(RuntimeError):
    """Raised when a dated immutable archive already contains other content."""


# CVE reporting history. The corpus is the retained archive plus the current
# report: one report per date, the last published that day. An observation is
# the first finding in a report that lists a CVE, which is the finding that
# owns that report's #cve-<id> anchor. History describes what dated reports
# said; it never claims that anything about the vulnerability itself changed.
HISTORY_INLINE_DATES = 5
LABEL_DIMENSIONS = ("severity", "exploitation_status", "action")
SEVERITY_ORDER = ("critical", "high", "medium", "low", "unknown")
ARCHIVE_PREVIEW_CVE_LIMIT = 4
ARCHIVE_PREVIEW_TITLE_LIMIT = 2


@dataclass(frozen=True)
class _Observation:
    report_date: date
    schema_version: int
    finding: Finding


def _short_date(value: date, reference: date) -> str:
    label = f"{value.strftime('%b')} {value.day}"
    return label if value.year == reference.year else f"{label}, {value.year}"


def _long_date(value: date, reference: date) -> str:
    label = f"{value.strftime('%B')} {value.day}"
    return label if value.year == reference.year else f"{label}, {value.year}"


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return singular if count == 1 else (plural or f"{singular}s")


def _cve_observations(
    corpus: list[ReportArtifact],
) -> dict[str, list[_Observation]]:
    observations: dict[str, list[_Observation]] = {}
    for artifact in corpus:
        seen: set[str] = set()
        for finding in artifact.findings:
            for cve in finding.cve_ids:
                if cve not in seen:
                    seen.add(cve)
                    observations.setdefault(cve, []).append(
                        _Observation(
                            artifact.report_date, artifact.schema_version, finding
                        )
                    )
    return observations


def _gaps(dates: list[date]) -> list[tuple[date, date]]:
    return [
        (before + timedelta(days=1), after - timedelta(days=1))
        for before, after in zip(dates, dates[1:])
        if (after - before).days > 1
    ]


def _label_text(finding: Finding) -> str:
    values = (
        finding.severity.value,
        finding.exploitation_status.value,
        finding.action.value,
    )
    return " · ".join(
        BADGE_LABELS[dimension][value]
        for dimension, value in zip(LABEL_DIMENSIONS, values)
    )


def _same_labels(left: Finding, right: Finding) -> bool:
    return (left.severity, left.exploitation_status, left.action) == (
        right.severity,
        right.exploitation_status,
        right.action,
    )


def _cve_note(
    cve: str,
    current: _Observation,
    earlier: list[_Observation],
    reference: date,
    owner: Finding | None = None,
) -> str:
    """One CVE's note in one current finding. ``owner`` is the report's first
    finding listing the CVE when that is another finding; it holds the CVE's
    anchor, and the report's history counts the CVE once."""
    head = f"<b>{html.escape(cve)}.</b> "
    if owner is not None:
        head += (
            f'This report lists it first under <a href="#{html.escape(owner.slug)}">'
            f"{html.escape(_display_title(owner))}</a>. "
        )
    if not earlier:
        return f"<li>{head}First report of this CVE in the retained archive.</li>"
    anchor = html.escape(cve.lower())
    count = len(earlier)
    shown = earlier[-HISTORY_INLINE_DATES:]
    links = " · ".join(
        f'<a href="reports/{item.report_date.isoformat()}.html#{anchor}">'
        f"{html.escape(_short_date(item.report_date, reference))}</a>"
        for item in shown
    )
    if count > len(shown):
        links += f' · <a href="reports/#history-{anchor}">all {count} dates</a>'
    text = (
        f"Reported on {count} earlier {_plural(count, 'report date')} since "
        f"{html.escape(_long_date(earlier[0].report_date, reference))}: {links}."
    )
    last = earlier[-1]
    when = html.escape(_long_date(last.report_date, reference))
    if last.schema_version != current.schema_version:
        kind = (
            "an earlier"
            if last.schema_version < current.schema_version
            else "a different"
        )
        if all(item.schema_version != current.schema_version for item in earlier):
            text += (
                f" That report used {kind} report format, so its labels are not compared."
                if count == 1
                else f" Those reports used {kind} report format, so their labels are not compared."
            )
        else:
            text += f" The {when} report used {kind} report format, so its labels are not compared."
        return f"<li>{head}{text}</li>"
    # The comparison unit is the earlier observation: that report's first
    # finding listing the CVE, not every finding in that report.
    earlier_keys = {reporting_key(ref.url) for ref in last.finding.reporting}
    current_keys: dict[str, ReportingReference] = {}
    for ref in current.finding.reporting:
        current_keys.setdefault(reporting_key(ref.url), ref)
    added = [ref for key, ref in current_keys.items() if key not in earlier_keys]
    if added:
        names = "; ".join(
            f'<a href="{html.escape(ref.url)}" target="_blank" rel="noopener noreferrer">'
            f"{html.escape(f'{ref.publisher} — {ref.title}')}</a>"
            for ref in added
        )
        noun = "a source" if len(added) == 1 else "sources"
        text += f" This finding cites {noun} the {when} finding did not: {names}."
    elif current_keys and set(current_keys) == earlier_keys:
        text += (
            f" This finding and the {when} finding cite the same "
            f"{_plural(len(earlier_keys), 'source')}."
        )
    if _same_labels(last.finding, current.finding):
        text += f" The {when} finding had the same labels."
    else:
        text += f" The {when} finding was labelled {html.escape(_label_text(last.finding))}."
    return f"<li>{head}{text}</li>"


def _history_summary(
    current_cves: list[str],
    observations: dict[str, list[_Observation]],
    current_date: date,
    previous: date,
) -> str:
    counts = {"new": 0, "previous": 0, "earlier": 0}
    for cve in current_cves:
        earlier = [o for o in observations[cve] if o.report_date < current_date]
        if not earlier:
            counts["new"] += 1
        elif earlier[-1].report_date == previous:
            counts["previous"] += 1
        else:
            counts["earlier"] += 1
    when = _long_date(previous, current_date)
    parts = [
        (counts["new"], "is new to it", "are new to it"),
        (
            counts["previous"],
            f"was also in the {when} report",
            f"were also in the {when} report",
        ),
        (counts["earlier"], "was last reported earlier", "were last reported earlier"),
    ]
    phrases = []
    for count, singular, plural in parts:
        if count:
            noun = f" {_plural(count, 'CVE')}" if not phrases else ""
            phrases.append(f"{count}{noun} {_plural(count, singular, plural)}")
    if len(phrases) == 1:
        joined = phrases[0]
    elif len(phrases) == 2:
        joined = " and ".join(phrases)
    else:
        joined = ", ".join(phrases[:-1]) + ", and " + phrases[-1]
    return (
        '<p id="cve-history-summary" class="vendor-guidance" role="note">'
        f"Compared with the retained archive: {html.escape(joined)}. "
        '<a href="reports/#cve-history">CVE reporting history</a></p>'
    )


def _date_ranges(gaps: list[tuple[date, date]], reference: date) -> str:
    return ", ".join(
        (
            _short_date(start, reference)
            if start == end
            else f"{_short_date(start, reference)}–{_short_date(end, reference)}"
        )
        for start, end in gaps
    )


def _archive_history_html(
    corpus: list[ReportArtifact], observations: dict[str, list[_Observation]]
) -> str:
    current = corpus[-1]
    reference = current.report_date
    dates = [artifact.report_date for artifact in corpus]
    first, last = dates[0], dates[-1]
    if first.year == last.year:
        span = f"from {_long_date(first, reference)} to {_long_date(last, reference)}, {last.year}"
    else:
        span = f"from {_edition_label(first)} to {_edition_label(last)}"
    sentences = [
        f"This archive holds {len(dates)} {_plural(len(dates), 'report date')} {span}, "
        "one report per date."
    ]
    gaps = _gaps(dates)
    if gaps:
        missing = sum((end - start).days + 1 for start, end in gaps)
        sentences.append(
            f"It has no report for {missing} {_plural(missing, 'date')} in that span "
            f"({_date_ranges(gaps, reference)}); nothing is known about those dates from here."
        )
    else:
        sentences.append("It has a report for every date in that span.")
    total = sum(len(artifact.findings) for artifact in corpus)
    named = sum(
        1 for artifact in corpus for finding in artifact.findings if finding.cve_ids
    )
    sentences.append(
        f"{named} of {total} findings name a CVE; the other {total - named} are not compared."
    )
    current_format = [
        a.report_date for a in corpus if a.schema_version == current.schema_version
    ]
    if (
        any(a.schema_version != current.schema_version for a in corpus)
        and current_format
    ):
        sentences.append(
            f"Reports before {_edition_label(min(current_format))} used an earlier report "
            "format, and labels are compared only within one format."
        )
    repeated = sorted(
        ((cve, items) for cve, items in observations.items() if len(items) >= 2),
        key=lambda pair: (-pair[1][-1].report_date.toordinal(), -len(pair[1]), pair[0]),
    )
    single = len(observations) - len(repeated)
    if repeated:
        listing = (
            f"{len(repeated)} {_plural(len(repeated), 'CVE appears', 'CVEs appear')} on more than "
            f"one report date and {_plural(len(repeated), 'is', 'are')} listed below, most recent "
            f"first; {single} {_plural(single, 'appears', 'appear')} on one report date only."
        )
    else:
        listing = "No CVE appears on more than one report date."
    items = []
    for cve, entries in repeated:
        anchor = html.escape(cve.lower())
        obs_severity_set = {item.finding.severity.value.lower() for item in entries}
        obs_severities = [
            severity for severity in SEVERITY_ORDER if severity in obs_severity_set
        ]
        obs_search = _normalize_search_text(
            [
                cve,
                *(item.finding.title for item in entries),
                *(item.report_date.isoformat() for item in entries),
                *(_short_date(item.report_date, reference) for item in entries),
                *_severity_search_terms(obs_severities),
            ]
        )
        links = " · ".join(
            (
                f'<a href="../index.html#{anchor}">'
                f"{html.escape(_short_date(item.report_date, reference))} (current report)</a>"
                if item.report_date == current.report_date
                else f'<a href="{item.report_date.isoformat()}.html#{anchor}">'
                f"{html.escape(_short_date(item.report_date, reference))}</a>"
            )
            for item in entries
        )
        items.append(
            f'<li id="history-{anchor}" '
            f'data-cve="{html.escape(cve, quote=True)}" '
            f'data-severities="{html.escape(",".join(obs_severities), quote=True)}" '
            f'data-search="{html.escape(obs_search, quote=True)}">'
            f"<b>{html.escape(cve)}</b>: "
            f"{len(entries)} report dates, "
            f"{html.escape(_short_date(entries[0].report_date, reference))} to "
            f"{html.escape(_short_date(entries[-1].report_date, reference))}. {links}</li>"
        )
    # Own plain markup: the report list's classes carry that list's contracts.
    return (
        '<section id="cve-history" aria-labelledby="cve-history-heading">'
        '<h2 id="cve-history-heading">CVE reporting history</h2>'
        f"<p>{html.escape(' '.join(sentences))}</p>"
        f"<p>{html.escape(listing)}</p>"
        + (
            f'<ul class="cve-history-list">{"".join(items)}</ul>'
            '<p id="cve-history-filter-empty" class="archive-filter-note" hidden>'
            "No multi-date CVEs match the current filters.</p>"
            if items
            else ""
        )
        + "</section>"
    )


def _history_view(
    current: ReportArtifact, archived: list[ReportArtifact]
) -> _HistoryView | None:
    """Both history surfaces, or None when the archive cannot anchor them."""
    if not archived or any(a.report_date >= current.report_date for a in archived):
        return None
    corpus = sorted([*archived, current], key=lambda artifact: artifact.report_date)
    observations = _cve_observations(corpus)
    previous = corpus[-2].report_date
    reference = current.report_date
    current_cves: list[str] = []
    notes: dict[str, list[str]] = {}
    for cve, items in observations.items():
        if items[-1].report_date != current.report_date:
            continue
        current_cves.append(cve)
    current_cves.sort(
        key=lambda cve: next(
            index
            for index, finding in enumerate(current.findings)
            if cve in finding.cve_ids
        )
    )
    # Every current finding listing a CVE gets its own note, compared on its
    # own labels and sources; dates, counts and anchors stay one per report.
    for finding in current.findings:
        for cve in dict.fromkeys(finding.cve_ids):
            items = observations[cve]
            first = items[-1].finding
            notes.setdefault(finding.slug, []).append(
                _cve_note(
                    cve,
                    _Observation(current.report_date, current.schema_version, finding),
                    items[:-1],
                    reference,
                    owner=None if first is finding else first,
                )
            )
    finding_notes = {
        finding.slug: (
            # Inside the finding's existing Reporting block: one per finding.
            f'<div class="finding-history" role="group" '
            f'aria-label="Earlier reporting for {html.escape(finding.title)}">'
            f"<strong>Earlier reporting</strong><ul>{''.join(notes[finding.slug])}</ul>"
            "</div>"
        )
        for finding in current.findings
        if finding.slug in notes
    }
    summary = (
        _history_summary(current_cves, observations, reference, previous)
        if current_cves
        else ""
    )
    archive = _archive_history_html(corpus, observations)
    for fragment in (summary, archive, *finding_notes.values()):
        _reject_active_content(fragment)
    return _HistoryView(summary, finding_notes, archive)


def _archive_connections_html(
    current: ReportArtifact, report_connections: ReportConnections
) -> str:
    reference = current.report_date
    source_count = len(report_connections.connections_by_source)
    edge_count = len(report_connections.all_connections)
    dates_count = len(report_connections.archive_dates_scanned)
    current_label = html.escape(_long_date(reference, reference))
    summary = (
        f"Across the {dates_count} prior {_plural(dates_count, 'report date')} "
        f"scanned within {report_connections.window_days} days of {current_label}, "
        f"{source_count} {_plural(source_count, 'source')} in the current report "
        f"{'connects' if source_count == 1 else 'connect'} to "
        f"{edge_count} earlier {_plural(edge_count, 'source item')}."
    )
    items: list[str] = []
    for connections in report_connections.connections_by_source.values():
        lead = connections[0]
        source_label = html.escape(f"{lead.source_publisher} — {lead.source_title}")
        links: list[str] = []
        for conn in connections:
            date_iso = conn.target_report_date.isoformat()
            href = html.escape(f"{date_iso}.html#{conn.target_anchor}", quote=True)
            date_label = html.escape(_short_date(conn.target_report_date, reference))
            days_label = (
                "1 day earlier"
                if conn.days_apart == 1
                else f"{conn.days_apart} days earlier"
            )
            basis_detail = html.escape(conn.basis_detail_label)
            epistemic = html.escape(conn.epistemic_label)
            target_label = html.escape(f"{conn.target_publisher} — {conn.target_title}")
            links.append(
                '<li class="source-connection-item">'
                f'<span class="source-connection-basis" title="{epistemic}">'
                f"{basis_detail}</span>"
                '<span aria-hidden="true"> · </span>'
                f'<a href="{href}">{date_label} ({html.escape(days_label)})</a>'
                '<span aria-hidden="true"> — </span>'
                f'<span class="source-connection-target">{target_label}</span>'
                "</li>"
            )
        items.append(
            "<li>"
            f'<p class="source-thread-heading"><a href="../index.html#source-coverage-and-review">'
            f"{source_label}</a></p>"
            f'<ul class="source-connections-list">{"".join(links)}</ul>'
            "</li>"
        )
    return (
        '<section id="source-connections-30d" aria-labelledby="source-connections-30d-heading">'
        '<h2 id="source-connections-30d-heading">30-day source connections</h2>'
        f"<p>{html.escape(summary)}</p>"
        f'<p class="connections-disclosure">{html.escape(report_connections.epistemic_disclosure)}</p>'
        f'<ul class="source-connections-archive-list">{"".join(items)}</ul>'
        "</section>"
    )


def _connections_view(
    current: ReportArtifact, archived: list[ReportArtifact]
) -> _ConnectionsView | None:
    """Build 30-day cross-report source connections for the current report and archive."""
    if not archived or current.schema_version != 5 or current.source_coverage is None:
        return None
    if any(artifact.report_date >= current.report_date for artifact in archived):
        return None
    report_connections = collect_report_connections(current, archived)
    if not report_connections.connections_by_source:
        return None
    source_count = len(report_connections.connections_by_source)
    edge_count = len(report_connections.all_connections)
    prior_dates = len(
        {conn.target_report_date for conn in report_connections.all_connections}
    )
    summary = (
        '<p id="source-connections-summary" class="vendor-guidance" role="note">'
        f"<strong>30-day source threads.</strong> "
        f"{source_count} {_plural(source_count, 'source')} in this report "
        f"{'connects' if source_count == 1 else 'connect'} to "
        f"{edge_count} earlier {_plural(edge_count, 'source')} across "
        f"{prior_dates} prior {_plural(prior_dates, 'report date')}. "
        '<a href="#related-30d-source-threads">Review 30-day source threads</a>'
        '<span aria-hidden="true"> · </span>'
        '<a href="reports/#source-connections-30d">Archive 30-day threads</a>'
        "</p>"
    )
    archive = _archive_connections_html(current, report_connections)
    _reject_active_content(summary)
    _reject_active_content(archive)
    return _ConnectionsView(report_connections, summary, archive)


def _markdown_sha256(source: str | bytes) -> str:
    raw = source if isinstance(source, bytes) else source.encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _current_findings_manifest(
    artifact: ReportArtifact, *, markdown_sha256: str | None = None
) -> dict[str, object]:
    finding_count, complete_cve_count, _label = _report_shape(artifact)
    cve_ids = list(
        dict.fromkeys(cve for finding in artifact.findings for cve in finding.cve_ids)
    )
    return {
        "schema_version": 1,
        "report_date": artifact.report_date.isoformat(),
        "generated_at": _timestamp(artifact.generated_at),
        "report_url": PUBLIC_ROOT,
        "finding_count": finding_count,
        "complete_cve_count": complete_cve_count,
        "cve_ids": cve_ids,
        "markdown_sha256": (
            markdown_sha256
            if markdown_sha256 is not None
            else _markdown_sha256(artifact.source)
        ),
    }


def _write_immutable(path: Path, content: str) -> None:
    if path.exists():
        if path.read_text() != content:
            raise ArchiveConflictError(
                f"Refusing to overwrite dated archive {path.stem} with different content"
            )
        return
    path.write_text(content)


def archive_previous_report(
    *,
    current_source: str,
    next_report: ReportArtifact,
    reports_path: Path,
    published_reports: Path | None = None,
) -> None:
    """Retain each replaced edition, plus the final report of each day."""
    current_report = parse_report_artifact(current_source)
    if next_report.report_date < current_report.report_date:
        raise ArchiveConflictError(
            "Refusing to publish a report older than the current report: "
            f"{next_report.report_date.isoformat()} < {current_report.report_date.isoformat()}"
        )
    current_name = f"{edition_stem(current_report.generated_at)}.md"
    next_name = f"{edition_stem(next_report.generated_at)}.md"
    # The transaction promotes just the new edition. Compare against retained
    # sources in place so retries cannot replace an existing edition.
    for name, source in (
        (current_name, current_source),
        (next_name, next_report.source),
    ):
        retained = (published_reports or reports_path) / name
        if retained.is_symlink() or (
            retained.exists() and retained.read_text() != source
        ):
            raise ArchiveConflictError(f"Conflicting retained edition {name}")
    if current_name == next_name:
        # Prose corrections can keep an edition URL. Replacing its findings
        # or colliding at subsecond precision would silently retarget links.
        if (
            current_report.generated_at != next_report.generated_at
            or current_report.report_date != next_report.report_date
            or [(f.slug, f.cve_ids) for f in current_report.findings]
            != [(f.slug, f.cve_ids) for f in next_report.findings]
        ):
            raise ArchiveConflictError(f"Conflicting current edition {current_name}")
        return
    if next_report.generated_at < current_report.generated_at:
        raise ArchiveConflictError("Refusing to publish an older report edition")

    reports_path.mkdir(parents=True, exist_ok=True)
    if next_report.report_date > current_report.report_date:
        archived_path = reports_path / f"{current_report.report_date.isoformat()}.md"
        _write_immutable(archived_path, current_source)
    _write_immutable(reports_path / current_name, current_source)


def _archive_entry(
    artifact: ReportArtifact, *, markdown_sha256: str | None = None
) -> ArchiveEntry:
    finding_count, complete_cve_count, _report_shape_label = _report_shape(artifact)
    return {
        "report_date": artifact.report_date.isoformat(),
        "generated_at": _timestamp(artifact.generated_at),
        "html_path": f"{artifact.report_date.isoformat()}.html",
        "markdown_path": f"{artifact.report_date.isoformat()}.md",
        "finding_count": finding_count,
        "cve_count": complete_cve_count,
        "markdown_sha256": (
            markdown_sha256
            if markdown_sha256 is not None
            else _markdown_sha256(artifact.source)
        ),
    }


def _normalize_search_text(parts: Sequence[str]) -> str:
    return " ".join(" ".join(parts).split()).lower()


def _artifact_severities(artifact: ReportArtifact) -> list[str]:
    present = {finding.severity.value.lower() for finding in artifact.findings}
    return [severity for severity in SEVERITY_ORDER if severity in present]


def _artifact_cves(artifact: ReportArtifact) -> list[str]:
    return sorted(
        {cve.upper() for finding in artifact.findings for cve in finding.cve_ids}
    )


def _severity_search_terms(severities: Sequence[str]) -> list[str]:
    terms: list[str] = []
    for severity in severities:
        terms.append(severity)
        label = BADGE_LABELS["severity"][severity]
        if label.lower() != severity:
            terms.append(label)
    return terms


def _action_search_terms(actions: Sequence[str]) -> list[str]:
    terms: list[str] = []
    for action in actions:
        terms.append(action)
        label = BADGE_LABELS["action"][action]
        if label.lower() != action:
            terms.append(label)
    return terms


def _archive_search_text(
    artifact: ReportArtifact, severities: Sequence[str], cves: Sequence[str]
) -> str:
    actions = list(
        dict.fromkeys(finding.action.value.lower() for finding in artifact.findings)
    )
    return _normalize_search_text(
        [
            artifact.report_date.isoformat(),
            _date_label(artifact.report_date),
            *(finding.title for finding in artifact.findings),
            *cves,
            *_severity_search_terms(severities),
            *_action_search_terms(actions),
        ]
    )


def _archive_item_preview_html(
    artifact: ReportArtifact, severities: Sequence[str], cves: Sequence[str]
) -> str:
    parts: list[str] = []
    if severities:
        pills = "".join(
            f'<span class="archive-severity" data-value="{html.escape(sev, quote=True)}">'
            f"{html.escape(BADGE_LABELS['severity'][sev])}</span>"
            for sev in severities
        )
        parts.append(f'<p class="archive-severities">{pills}</p>')
    if cves:
        shown = cves[:ARCHIVE_PREVIEW_CVE_LIMIT]
        cve_spans = ", ".join(
            f'<span class="archive-cve">{html.escape(cve)}</span>' for cve in shown
        )
        overflow = len(cves) - len(shown)
        suffix = f" +{overflow} more" if overflow > 0 else ""
        parts.append(f'<p class="archive-item-preview">{cve_spans}{suffix}</p>')
    elif artifact.findings:
        shown_titles = [
            _display_title(finding)
            for finding in artifact.findings[:ARCHIVE_PREVIEW_TITLE_LIMIT]
        ]
        preview = " · ".join(html.escape(title) for title in shown_titles)
        overflow = len(artifact.findings) - len(shown_titles)
        suffix = f" · +{overflow} more" if overflow > 0 else ""
        parts.append(f'<p class="archive-item-preview">{preview}{suffix}</p>')
    return "".join(parts)


def _archive_trends_html(current: ReportArtifact, trends: dict[str, Any]) -> str:
    """Render the compact 30-day archive trends summary on /reports/."""
    reference = current.report_date
    window_days = int(trends["window_days"])
    earliest = date.fromisoformat(str(trends["earliest_report_date"]))
    window = trends["current_window"]
    prior = trends["prior_window_comparison"]
    report_dates = int(window["report_date_count"])
    missing_count = int(window["missing_date_count"])
    distinct_cves = int(window["distinct_cve_count"])
    distinct_rate = window["distinct_cves_per_report_date"]
    newly_observed = window["newly_observed_cve_count"]

    coverage_value = f"{report_dates} of {window_days} UTC dates"
    coverage_note = (
        f"History begins {_edition_label(earliest)}; "
        f"{missing_count} missing {_plural(missing_count, 'date')} in window."
    )

    if newly_observed is None:
        new_value = "Unmeasured"
        new_note = "Archive starts inside the current window; no pre-window baseline."
    else:
        new_count = int(newly_observed)
        new_value = str(new_count)
        new_note = (
            f"{_plural(new_count, 'CVE')} first seen in this {window_days}-day window."
        )

    comparison_state = str(prior["comparison_state"])
    if comparison_state == "unmeasured":
        reason = str(prior["unmeasured_reason"] or "")
        prior_value = "Unmeasured"
        prior_note = (
            "Archive begins inside the prior 30-day window."
            if reason == "archive_starts_within_prior_window"
            else "No dated reports exist in the prior 30-day window."
        )
    else:
        delta = int(prior["distinct_cve_delta"])
        rate_delta = float(prior["distinct_cves_per_report_date_delta"])
        prior_dates = int(prior["report_date_count"])
        prior_missing = int(prior["missing_date_count"])
        prior_value = f"{delta:+d} CVEs ({rate_delta:+.2f}/date)"
        if comparison_state == "partial_date_coverage":
            prior_note = (
                f"Partial coverage: {prior_dates} prior report "
                f"{_plural(prior_dates, 'date')} ({prior_missing} missing)."
            )
        else:
            prior_note = f"Compared with {prior_dates} prior report dates."

    recurring_items: list[str] = []
    for row in trends["recurring_cves"]:
        cve_id = str(row["cve_id"])
        latest_iso = str(row["latest_reported_date"])
        latest_date = date.fromisoformat(latest_iso)
        anchor = html.escape(cve_id.lower(), quote=True)
        href = (
            f"../index.html#{anchor}"
            if latest_date == reference
            else f"{latest_iso}.html#{anchor}"
        )
        win_dates = int(row["window_report_dates"])
        total_dates = int(row["total_archive_dates"])
        latest_label = _short_date(latest_date, reference)
        if latest_date == reference:
            latest_label = f"{latest_label} (current)"
        recurring_items.append(
            "<li>"
            f'<a class="archive-cve" href="{href}">{html.escape(cve_id)}</a>'
            '<span class="archive-trends-meta">'
            f"{win_dates} {_plural(win_dates, 'date')} in {window_days}d · "
            f"{total_dates} total · latest {html.escape(latest_label)}"
            "</span>"
            "</li>"
        )

    if recurring_items:
        recurring_block = (
            '<h3 class="archive-trends-subheading">Top recurring CVEs (30 days)</h3>'
            f'<ul class="archive-trends-recurring">{"".join(recurring_items)}</ul>'
        )
    else:
        recurring_block = (
            '<p class="archive-trends-empty">'
            f"No CVE appears on more than one report date in this {window_days}-day window."
            "</p>"
        )

    rendered = (
        '<section id="archive-trends-30d" class="archive-trends" '
        'aria-labelledby="archive-trends-30d-heading">'
        '<div class="archive-trends-header">'
        '<h2 id="archive-trends-30d-heading">30-day archive summary</h2>'
        '<a class="archive-trends-feed" href="trends.json">'
        "Machine-readable trends (JSON)</a>"
        "</div>"
        '<dl class="archive-trends-stats">'
        '<div class="archive-trends-stat">'
        "<dt>Window coverage</dt>"
        f"<dd><strong>{html.escape(coverage_value)}</strong>"
        f"<span>{html.escape(coverage_note)}</span></dd>"
        "</div>"
        '<div class="archive-trends-stat archive-trends-stat-primary">'
        "<dt>Distinct CVEs (30d)</dt>"
        f"<dd><strong>{distinct_cves}</strong>"
        f"<span>{distinct_rate:.2f} distinct CVEs per report date.</span></dd>"
        "</div>"
        '<div class="archive-trends-stat">'
        "<dt>Newly observed (30d)</dt>"
        f"<dd><strong>{html.escape(new_value)}</strong>"
        f"<span>{html.escape(new_note)}</span></dd>"
        "</div>"
        '<div class="archive-trends-stat">'
        "<dt>Prior 30d comparison</dt>"
        f"<dd><strong>{html.escape(prior_value)}</strong>"
        f"<span>{html.escape(prior_note)}</span></dd>"
        "</div>"
        "</dl>"
        f'<p class="archive-trends-disclosure">{html.escape(str(trends["epistemic_disclosure"]))}</p>'
        f"{recurring_block}"
        "</section>"
    )
    _reject_active_content(rendered)
    return rendered


def _archive_filter_html(report_count: int) -> str:
    if report_count <= 0:
        return ""
    options = ['<option value="">All severities</option>']
    for severity in SEVERITY_ORDER:
        label = BADGE_LABELS["severity"][severity]
        options.append(
            f'<option value="{html.escape(severity, quote=True)}">'
            f"{html.escape(label)}</option>"
        )
    status_text = (
        f"Showing all {report_count} retained {_plural(report_count, 'report')}."
    )
    rendered = (
        '<section class="archive-filter" aria-label="Filter archived reports">'
        '<div class="archive-filter-controls">'
        '<div class="archive-filter-field archive-filter-field-search">'
        '<label for="archive-search">Search reports</label>'
        '<input id="archive-search" name="q" type="search" autocomplete="off" '
        'placeholder="CVE ID, product, finding, or date">'
        "</div>"
        '<div class="archive-filter-field archive-filter-field-severity">'
        '<label for="archive-severity">Severity</label>'
        f'<select id="archive-severity" name="severity">{"".join(options)}</select>'
        "</div>"
        '<div class="archive-filter-actions">'
        '<button id="archive-filter-reset" type="button" disabled>Reset filters</button>'
        "</div>"
        "</div>"
        '<p id="archive-filter-status" class="archive-filter-status" '
        f'role="status" aria-live="polite">{html.escape(status_text)}</p>'
        "</section>"
    )
    _reject_active_content(rendered)
    return rendered


def _archive_filter_empty_html(report_count: int) -> str:
    if report_count <= 0:
        return ""
    rendered = (
        '<div id="archive-filter-empty" class="archive-empty archive-filter-empty" hidden>'
        "<p>No archived reports match the current filters.</p>"
        '<p><button class="archive-filter-empty-reset" type="button">Reset filters</button></p>'
        "</div>"
    )
    _reject_active_content(rendered)
    return rendered


def _archive_items(
    entries: Sequence[ArchiveEntry], artifacts: Sequence[ReportArtifact]
) -> str:
    if not entries:
        return '<li class="archive-empty">No archived reports yet.</li>'
    items = []
    for entry, artifact in zip(entries, artifacts, strict=True):
        report_date = str(entry["report_date"])
        findings = entry["finding_count"]
        cves_count = entry["cve_count"]
        finding_label = "finding" if findings == 1 else "findings"
        cve_label = "CVE" if cves_count == 1 else "CVEs"
        severities = _artifact_severities(artifact)
        cves = _artifact_cves(artifact)
        search_text = _archive_search_text(artifact, severities, cves)
        preview_html = _archive_item_preview_html(artifact, severities, cves)
        items.append(
            f'<li class="archive-item" '
            f'data-report-date="{html.escape(report_date, quote=True)}" '
            f'data-severities="{html.escape(",".join(severities), quote=True)}" '
            f'data-cves="{html.escape(",".join(cves), quote=True)}" '
            f'data-search="{html.escape(search_text, quote=True)}">'
            "<article>"
            f'<h2><a href="{html.escape(str(entry["html_path"]))}">Report for {html.escape(report_date)}</a></h2>'
            f"<p>{findings} {finding_label} · {cves_count} {cve_label}</p>"
            f"{preview_html}"
            f'<p><a href="{html.escape(str(entry["markdown_path"]))}">Source Markdown</a></p>'
            "</article></li>"
        )
    rendered = "".join(items)
    _reject_active_content(rendered)
    return rendered


def _site_cache_path() -> Path | None:
    raw = os.environ.get(SITE_CACHE_ENV_VAR)
    if raw is None:
        return DEFAULT_SITE_CACHE_PATH
    stripped = raw.strip()
    return Path(stripped) if stripped else None


def _update_hash_field(digest: Any, name: str, data: bytes) -> None:
    digest.update(name.encode("utf-8"))
    digest.update(b"\0")
    digest.update(str(len(data)).encode("ascii"))
    digest.update(b"\0")
    digest.update(data)
    digest.update(b"\0")


def _archive_cache_base_digest(*, template_path: Path, asset_version: str) -> str:
    digest = hashlib.sha256()
    _update_hash_field(digest, "schema", SITE_CACHE_SCHEMA_VERSION.encode("ascii"))
    _update_hash_field(digest, "python", sys.version.encode("utf-8"))
    for package in CACHE_PACKAGES:
        _update_hash_field(digest, f"package:{package}", version(package).encode())
    for path in CACHE_CODE_DEPENDENCIES:
        name = path.relative_to(REPO_ROOT).as_posix()
        _update_hash_field(digest, f"code:{name}", path.read_bytes())
    for path in OPTIONAL_CACHE_DEPENDENCIES:
        data = path.read_bytes() if path.is_file() else b""
        _update_hash_field(digest, f"opt:{path.name}", data)
    for path in sorted(template_path.rglob("*")):
        if path.is_file():
            name = path.relative_to(template_path).as_posix()
            _update_hash_field(digest, f"template:{name}", path.read_bytes())
    _update_hash_field(digest, "asset_version", asset_version.encode("utf-8"))
    _update_hash_field(digest, "public_root", PUBLIC_ROOT.encode("utf-8"))
    _update_hash_field(
        digest, "digest_origin", emitted_origin("SentryDigest").encode("utf-8")
    )
    return digest.hexdigest()


def _archive_cache_key(
    *,
    base_digest: str,
    root_prefix: str,
    markdown_path: str,
    canonical_url: str,
    relative_age: bool,
    source_bytes: bytes,
) -> str:
    digest = hashlib.sha256()
    _update_hash_field(digest, "base", base_digest.encode("ascii"))
    _update_hash_field(digest, "root_prefix", root_prefix.encode("utf-8"))
    _update_hash_field(digest, "markdown_path", markdown_path.encode("utf-8"))
    _update_hash_field(digest, "canonical_url", canonical_url.encode("utf-8"))
    _update_hash_field(digest, "relative_age", b"1" if relative_age else b"0")
    _update_hash_field(digest, "source_bytes", source_bytes)
    return digest.hexdigest()


def _serialize_archive_coverage(
    coverage: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(coverage, dict):
        return None
    plan = coverage.get("plan")
    if not isinstance(plan, dict) or not isinstance(plan.get("sources"), list):
        return None
    return {
        "cited_source_keys": list(coverage.get("cited_source_keys", ())),
        "plan": {
            "sources": [
                {
                    "key": row["key"],
                    "url": row["url"],
                    "title": row["title"],
                    "publisher": row["publisher"],
                    "cves": list(row.get("cves", ())),
                    "metadata_cves": list(row.get("metadata_cves", ())),
                    "reason_codes": list(row.get("reason_codes", ())),
                    "links": list(row.get("links", ())),
                }
                for row in plan["sources"]
                if isinstance(row, dict)
            ]
        },
    }


def _deserialize_archive_coverage(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    raw_cited = raw.get("cited_source_keys")
    plan = raw.get("plan")
    if (
        not isinstance(raw_cited, list)
        or not all(isinstance(key, str) for key in raw_cited)
        or not isinstance(plan, dict)
    ):
        return None
    raw_sources = plan.get("sources")
    if not isinstance(raw_sources, list):
        return None
    sources: list[dict[str, Any]] = []
    for row in raw_sources:
        if not isinstance(row, dict):
            return None
        if not all(
            field in row and isinstance(row[field], str)
            for field in ("key", "url", "title", "publisher")
        ):
            return None
        if not all(
            field in row
            and isinstance(row[field], list)
            and all(isinstance(item, str) for item in row[field])
            for field in ("cves", "metadata_cves", "reason_codes", "links")
        ):
            return None
        sources.append(
            {
                "key": row["key"],
                "url": row["url"],
                "title": row["title"],
                "publisher": row["publisher"],
                "cves": list(row["cves"]),
                "metadata_cves": list(row["metadata_cves"]),
                "reason_codes": list(row["reason_codes"]),
                "links": list(row["links"]),
            }
        )
    return {
        "cited_source_keys": list(raw_cited),
        "plan": {"sources": sources},
    }


def _serialize_archive_entry(
    artifact: ReportArtifact, dated_html: str
) -> dict[str, Any]:
    artifact_payload: dict[str, Any] = {
        "schema_version": artifact.schema_version,
        "report_date": artifact.report_date.isoformat(),
        "generated_at": _timestamp(artifact.generated_at),
        "digest_issue_url": artifact.digest_issue_url,
        "findings": [
            {
                "title": finding.title,
                "slug": finding.slug,
                "severity": finding.severity.value,
                "exploitation_status": finding.exploitation_status.value,
                "action": finding.action.value,
                "cve_ids": list(finding.cve_ids),
                "reporting": [
                    {
                        "publisher": ref.publisher,
                        "title": ref.title,
                        "url": ref.url,
                        "digest_fragment": ref.digest_fragment,
                    }
                    for ref in finding.reporting
                ],
            }
            for finding in artifact.findings
        ],
    }
    serialized_coverage = _serialize_archive_coverage(artifact.source_coverage)
    if serialized_coverage is not None:
        artifact_payload["source_coverage"] = serialized_coverage
    return {
        "html": dated_html,
        "artifact": artifact_payload,
    }


def _deserialize_archive_entry(raw: Any) -> tuple[ReportArtifact, str] | None:
    if not isinstance(raw, dict):
        return None
    dated_html = raw.get("html")
    artifact_data = raw.get("artifact")
    if not isinstance(dated_html, str) or not isinstance(artifact_data, dict):
        return None
    try:
        schema_version = artifact_data["schema_version"]
        if type(schema_version) is not int:
            return None
        report_date_str = artifact_data["report_date"]
        generated_at_str = artifact_data["generated_at"]
        digest_issue_url = artifact_data.get("digest_issue_url")
        raw_findings = artifact_data["findings"]
        if (
            not isinstance(report_date_str, str)
            or not isinstance(generated_at_str, str)
            or (digest_issue_url is not None and not isinstance(digest_issue_url, str))
            or not isinstance(raw_findings, list)
        ):
            return None
        report_date = date.fromisoformat(report_date_str)
        generated_at = datetime.fromisoformat(generated_at_str.replace("Z", "+00:00"))
        if generated_at.tzinfo is None or generated_at.utcoffset() is None:
            return None
        findings: list[Finding] = []
        for item in raw_findings:
            if not isinstance(item, dict):
                return None
            raw_cves = item["cve_ids"]
            raw_reporting = item["reporting"]
            if (
                not isinstance(item["title"], str)
                or not isinstance(item["slug"], str)
                or not isinstance(raw_cves, list)
                or not all(isinstance(cve, str) for cve in raw_cves)
                or not isinstance(raw_reporting, list)
            ):
                return None
            reporting: list[ReportingReference] = []
            for ref in raw_reporting:
                if not isinstance(ref, dict) or not all(
                    isinstance(ref[field], str)
                    for field in ("publisher", "title", "url", "digest_fragment")
                ):
                    return None
                reporting.append(
                    ReportingReference(
                        publisher=ref["publisher"],
                        title=ref["title"],
                        url=ref["url"],
                        digest_fragment=ref["digest_fragment"],
                    )
                )
            findings.append(
                Finding(
                    title=item["title"],
                    slug=item["slug"],
                    severity=Severity(item["severity"]),
                    exploitation_status=ExploitationStatus(item["exploitation_status"]),
                    action=Action(item["action"]),
                    cve_ids=tuple(raw_cves),
                    reporting=tuple(reporting),
                )
            )
        raw_coverage = artifact_data.get("source_coverage")
        source_coverage: dict[str, Any] | None = None
        if schema_version == 5:
            source_coverage = _deserialize_archive_coverage(raw_coverage)
            if source_coverage is None:
                return None
        artifact = ReportArtifact(
            schema_version=schema_version,
            report_date=report_date,
            generated_at=generated_at,
            body="",
            source="",
            findings=tuple(findings),
            digest_issue_url=digest_issue_url,
            source_coverage=source_coverage,
        )
        return artifact, dated_html
    except (KeyError, TypeError, ValueError):
        return None


# The cache is one JSON document with one entry on each line between these two.
CACHE_FIRST_LINE = (
    f'{{"schema_version":"{SITE_CACHE_SCHEMA_VERSION}","entries":{{\n'.encode("ascii")
)
CACHE_LAST_LINE = b"}}\n"
CACHE_ENTRY_START = re.compile(rb'"([0-9a-f]{64})":')


def _cache_positions(source: BinaryIO) -> dict[str, int] | None:
    """Return where each entry's line starts, or None if the file is unusable."""
    if source.readline(len(CACHE_FIRST_LINE)) != CACHE_FIRST_LINE:
        return None
    positions: dict[str, int] = {}
    while True:
        start = source.tell()
        line = source.readline()
        if line == CACHE_LAST_LINE:
            return positions
        entry = CACHE_ENTRY_START.match(line)
        if entry is None:
            return None
        positions[entry[1].decode("ascii")] = start


class _SiteCache:
    """The archive page cache, read and written one page at a time.

    Only the position of each stored entry stays in memory, so a build does not
    hold every archived page at once. I/O errors turn the cache off silently.
    """

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._source: BinaryIO | None = None
        self._output: BinaryIO | None = None
        self._output_path: Path | None = None
        self._stored: dict[str, int] | None = None
        self._active: list[str] = []
        if path is None:
            return
        try:
            self._source = path.open("rb")
            self._stored = _cache_positions(self._source)
        except OSError:
            self._stored = None

    def __enter__(self) -> _SiteCache:
        return self

    def __exit__(self, *_error: object) -> None:
        self._discard()
        if self._source is not None:
            self._source.close()

    def get(self, key: str) -> Any:
        """Return one stored entry, or None when it is missing or unreadable."""
        if not self._stored or key not in self._stored:
            return None
        try:
            return json.loads(b"{" + self._line(key) + b"}")[key]
        except (OSError, ValueError):
            return None

    def keep(self, key: str) -> None:
        """Carry a stored entry over to the next cache file."""
        self._active.append(key)
        if self._output is not None:
            self._append(key, None)

    def add(self, key: str, entry: dict[str, Any]) -> None:
        """Store a new entry."""
        if self._path is None:
            return
        self._start()
        self._active.append(key)
        self._append(key, entry)

    def commit(self) -> None:
        """Replace the cache file if this build used a different set of entries."""
        if self._path is None or (
            self._output is None
            and self._stored is not None
            and set(self._stored) == set(self._active)
        ):
            return
        self._start()
        if self._output is None or self._output_path is None:
            return
        try:
            self._output.write((b"\n" if self._active else b"") + CACHE_LAST_LINE)
            self._output.close()
            os.replace(self._output_path, self._path)
            self._output = self._output_path = None
        except OSError:
            self._discard()

    def _line(self, key: str) -> bytes:
        assert self._source is not None and self._stored is not None
        self._source.seek(self._stored[key])
        line = self._source.readline()
        if not line.startswith(f'"{key}":'.encode()) or not line.endswith(b"\n"):
            raise ValueError("The cache file changed during the build")
        return line.rstrip(b",\n")

    def _start(self) -> None:
        """Open the next cache file and copy the entries kept so far into it."""
        if self._output is not None or self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            handle = tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=f".{self._path.name}.",
                suffix=".tmp",
                dir=self._path.parent,
                delete=False,
            )
            self._output = cast(BinaryIO, handle)
            self._output_path = Path(handle.name)
            self._output.write(CACHE_FIRST_LINE)
        except OSError:
            self._discard()
            return
        kept, self._active = self._active, []
        for key in kept:
            self.keep(key)

    def _append(self, key: str, entry: dict[str, Any] | None) -> None:
        if self._output is None:
            return
        try:
            if entry is None:
                line = self._line(key)
            else:
                line = json.dumps({key: entry}, separators=(",", ":"))[1:-1].encode()
            self._output.write((b",\n" if len(self._active) > 1 else b"") + line)
        except (OSError, ValueError):
            self._discard()

    def _discard(self) -> None:
        """Drop any unfinished cache file and stop writing one."""
        self._path = None
        try:
            if self._output is not None:
                self._output.close()
        except OSError:
            pass
        try:
            if self._output_path is not None:
                self._output_path.unlink(missing_ok=True)
        except OSError:
            pass
        self._output = self._output_path = None


def _archived_page(
    archived_path: Path,
    source_bytes: bytes,
    *,
    cache: _SiteCache,
    base_digest: str | None,
    template_path: Path,
    asset_version: str,
) -> tuple[ReportArtifact, str]:
    """Return one archived report and its page, from the cache when unchanged."""
    expected_stem = archived_path.stem
    if base_digest is not None:
        lookup_key = _archive_cache_key(
            base_digest=base_digest,
            root_prefix="../",
            markdown_path=f"{expected_stem}.md",
            canonical_url=f"{PUBLIC_ROOT}reports/{expected_stem}.html",
            relative_age=False,
            source_bytes=source_bytes,
        )
        cached_result = _deserialize_archive_entry(cache.get(lookup_key))
        if (
            cached_result is not None
            and cached_result[0].report_date.isoformat() == expected_stem
        ):
            cache.keep(lookup_key)
            return cached_result

    archived = parse_report_artifact(archived_path.read_text())
    markdown_path = f"{archived.report_date.isoformat()}.md"
    canonical_url = f"{PUBLIC_ROOT}reports/{archived.report_date.isoformat()}.html"
    dated_html = _render_report_page(
        archived,
        template_path=template_path,
        asset_version=asset_version,
        root_prefix="../",
        markdown_path=markdown_path,
        canonical_url=canonical_url,
        relative_age=False,
    )
    if base_digest is not None:
        store_key = _archive_cache_key(
            base_digest=base_digest,
            root_prefix="../",
            markdown_path=markdown_path,
            canonical_url=canonical_url,
            relative_age=False,
            source_bytes=source_bytes,
        )
        cache.add(store_key, _serialize_archive_entry(archived, dated_html))
    return archived, dated_html


def _inline_stylesheet(page: str, *, css: str, href: str) -> str:
    """Carry the styles in an entry page, so text paints without a second request.

    Dated pages keep the shared file: repeating it in each would grow the archive.
    """
    link = f'<link rel="stylesheet" href="{href}">'
    if page.count(link) != 1 or "</style" in css.casefold():
        raise SiteBuildError("Cannot inline the site stylesheet")
    return page.replace(link, f"<style>{css}</style>")


def build_site(*, report_path: Path, output_path: Path, template_path: Path) -> str:
    """Build the current report and daily archive, returning their asset version."""
    report_bytes = report_path.read_bytes()
    artifact = parse_report_artifact(report_bytes.decode("utf-8"))
    report_markdown_sha256 = _markdown_sha256(report_bytes)
    output_path.mkdir(parents=True, exist_ok=True)
    reports_path = output_path / "reports"
    reports_path.mkdir(parents=True, exist_ok=True)
    assets_path = output_path / "assets"
    assets_path.mkdir(parents=True, exist_ok=True)
    vendor_path = assets_path / "vendor"
    vendor_path.mkdir(parents=True, exist_ok=True)

    css = (template_path / "site.css").read_text()
    script = (template_path / "report.js").read_text()
    theme_bootstrap = (template_path / "theme-bootstrap.js").read_text()
    dompurify = (template_path / "vendor" / "dompurify.min.js").read_text()
    dompurify_license = (template_path / "vendor" / "DOMPURIFY-LICENSE.txt").read_text()
    asset_version = hashlib.sha256(
        (css + script + theme_bootstrap + dompurify).encode()
    ).hexdigest()[:12]
    (assets_path / "site.css").write_text(css)
    (assets_path / "report.js").write_text(script)
    (vendor_path / "dompurify.min.js").write_text(dompurify)
    (vendor_path / "DOMPURIFY-LICENSE.txt").write_text(dompurify_license)

    cache_path = _site_cache_path()
    base_digest: str | None = None
    if cache_path is not None:
        try:
            base_digest = _archive_cache_base_digest(
                template_path=template_path, asset_version=asset_version
            )
        except (OSError, PackageNotFoundError):
            base_digest = None

    archived_artifacts: list[ReportArtifact] = []
    archived_digests: list[str] = []
    with _SiteCache(cache_path if base_digest is not None else None) as cache:
        for archived_path in sorted(reports_path.glob("????-??-??.md"), reverse=True):
            source_bytes = archived_path.read_bytes()
            archived, dated_html = _archived_page(
                archived_path,
                source_bytes,
                cache=cache,
                base_digest=base_digest,
                template_path=template_path,
                asset_version=asset_version,
            )
            # Each page is written before the next is read, and later steps use
            # only the findings, so page text never adds up across the archive.
            dated_path = reports_path / f"{archived.report_date.isoformat()}.html"
            if not dated_path.exists() or dated_path.read_text() != dated_html:
                dated_path.write_text(dated_html)
            archived_artifacts.append(replace(archived, body="", source=""))
            archived_digests.append(_markdown_sha256(source_bytes))
        cache.commit()

    # History is optional: a failure here never holds back the report.
    try:
        history = _history_view(artifact, archived_artifacts)
    except Exception as error:  # noqa: BLE001
        print(
            f"Warning: CVE reporting history omitted ({type(error).__name__})",
            file=sys.stderr,
        )
        history = None

    # 30-day source connections are optional: a failure never holds back publication.
    try:
        connections = _connections_view(artifact, archived_artifacts)
    except Exception as error:  # noqa: BLE001
        print(
            f"Warning: 30-day source connections omitted ({type(error).__name__})",
            file=sys.stderr,
        )
        connections = None

    latest_html = _render_report_page(
        artifact,
        template_path=template_path,
        asset_version=asset_version,
        root_prefix="",
        markdown_path="index.md",
        canonical_url=PUBLIC_ROOT,
        relative_age=True,
        history=history,
        connections=connections,
    )
    stylesheet = f"assets/site.css?v={asset_version}"
    latest_html = _inline_stylesheet(latest_html, css=css, href=stylesheet)
    (output_path / "index.html").write_text(latest_html)
    (output_path / "current-findings.json").write_text(
        json.dumps(
            _current_findings_manifest(
                artifact, markdown_sha256=report_markdown_sha256
            ),
            indent=2,
            sort_keys=False,
        )
        + "\n"
    )

    entries = [
        _archive_entry(archived, markdown_sha256=digest)
        for archived, digest in zip(archived_artifacts, archived_digests, strict=True)
    ]
    manifest = {"schema_version": 1, "reports": entries}
    (reports_path / "index.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=False) + "\n"
    )
    trends = build_archive_trends(artifact, archived_artifacts, public_root=PUBLIC_ROOT)
    (reports_path / "trends.json").write_text(
        json.dumps(trends, indent=2, sort_keys=False) + "\n"
    )
    count = len(entries)
    count_label = f"{count} report{'s' if count != 1 else ''} available"
    if entries:
        oldest = min(archived.report_date for archived in archived_artifacts)
        archive_context = (
            "Reports accumulate through daily rollovers. Retained history begins "
            f"{_date_label(oldest)}."
        )
    else:
        archive_context = (
            "Reports accumulate through daily rollovers. Retained history begins "
            f"with the {_date_label(artifact.report_date)} report at the first date change."
        )
    archive_html = _template(
        template_path / "archive.html",
        {
            "ASSET_VERSION": asset_version,
            "REPORT_COUNT": count_label,
            "ARCHIVE_CONTEXT": archive_context,
            "ARCHIVE_TRENDS": _archive_trends_html(artifact, trends),
            "ARCHIVE_FILTER": _archive_filter_html(count),
            "ARCHIVE_ITEMS": _archive_items(entries, archived_artifacts),
            "ARCHIVE_FILTER_EMPTY": _archive_filter_empty_html(count),
            "CVE_HISTORY": history.archive_html if history is not None else "",
            "SOURCE_CONNECTIONS": (
                connections.archive_html if connections is not None else ""
            ),
            "THEME_BOOTSTRAP": theme_bootstrap.strip(),
            "ARCHIVE_IDENTITY_JSON": _json_ld_script_payload(
                {
                    "@context": "https://schema.org",
                    "@type": "CollectionPage",
                    "name": "SentryInsight Report Archive",
                    "url": f"{PUBLIC_ROOT}reports/",
                    "description": "Dated SentryInsight exploitation intelligence reports.",
                    "author": dict(CANONICAL_AUTHOR_JSON_LD),
                }
            ),
        },
    )
    archive_html = _inline_stylesheet(archive_html, css=css, href=f"../{stylesheet}")
    (reports_path / "index.html").write_text(archive_html)
    sitemap_urls = [
        PUBLIC_ROOT,
        f"{PUBLIC_ROOT}reports/",
        *(f"{PUBLIC_ROOT}reports/{entry['html_path']}" for entry in entries),
    ]
    sitemap = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "".join(
            f"  <url><loc>{html.escape(url)}</loc></url>\n" for url in sitemap_urls
        )
        + "</urlset>\n"
    )
    (output_path / "sitemap.xml").write_text(sitemap)
    (output_path / "llms.txt").write_text(_render_llms_txt(artifact, entries))
    (output_path / "robots.txt").write_text(_render_robots_txt(), encoding="utf-8")
    return asset_version


def _render_robots_txt() -> str:
    """Render deterministic /robots.txt crawl policy and sitemap discovery."""
    return "User-agent: *\n" "Allow: /\n" "\n" f"Sitemap: {PUBLIC_ROOT}sitemap.xml\n"


def _render_llms_txt(artifact: ReportArtifact, entries: Sequence[ArchiveEntry]) -> str:
    """Render deterministic /llms.txt machine-context index for SentryInsight."""
    finding_count, complete_cve_count, _shape = _report_shape(artifact)
    finding_label = _plural(finding_count, "finding")
    cve_label = _plural(complete_cve_count, "CVE")
    recent_entries = sorted(
        entries, key=lambda entry: str(entry["report_date"]), reverse=True
    )[:LLMS_ARCHIVE_LIMIT]

    lines = [
        "# SentryInsight",
        "",
        "> Daily CVE exploitation intelligence and defensive triage reports built from curated cybersecurity reporting.",
        "",
        (
            "SentryInsight publishes structured vulnerability exploitation intelligence "
            f"at {PUBLIC_ROOT} for rapid defensive triage. Every finding is grounded in "
            "supplied reporting with verified quotes, cohort-level version scoping "
            "(marking unresolved ranges explicitly rather than extrapolating), and "
            "explicit unconfirmed per-CVE exploitation labels whenever cited sources "
            "do not directly confirm in-the-wild attacks. Verify NVD and vendor "
            "guidance before taking operational action."
        ),
        "",
        "## Current Report and Machine Feeds",
        "",
        (
            f"- [Latest Report (Markdown)]({PUBLIC_ROOT}index.md): "
            f"Canonical Markdown twin for {artifact.report_date.isoformat()} "
            f"({finding_count} {finding_label}, {complete_cve_count} {cve_label})."
        ),
        (
            f"- [Active CVE Findings Feed (JSON)]({PUBLIC_ROOT}current-findings.json): "
            "Machine-readable manifest of current report date, finding count, and CVE IDs."
        ),
        (
            f"- [Archive Report Manifest (JSON)]({PUBLIC_ROOT}reports/index.json): "
            "Complete index of retained dated reports with Markdown and HTML paths."
        ),
        (
            f"- [30-Day Exploitation Trends (JSON)]({PUBLIC_ROOT}reports/trends.json): "
            "Longitudinal 30-day archive summary of recurring and newly observed CVEs "
            "with explicit coverage disclosures."
        ),
        "",
        "## Recent Archived Reports (Markdown)",
        "",
    ]
    if recent_entries:
        for entry in recent_entries:
            report_date = str(entry["report_date"])
            md_path = str(entry["markdown_path"])
            entry_findings = int(entry["finding_count"])
            entry_cves = int(entry["cve_count"])
            lines.append(
                f"- [{report_date} Report (Markdown)]({PUBLIC_ROOT}reports/{md_path}): "
                f"{entry_findings} {_plural(entry_findings, 'finding')}, "
                f"{entry_cves} {_plural(entry_cves, 'CVE')}."
            )
    else:
        lines.append("- No archived reports yet.")

    digest_origin = emitted_origin("SentryDigest")
    grc_origin = emitted_origin("GRCInsight")
    lines.extend(
        [
            "",
            "## Related Portfolio Surfaces",
            "",
            (
                f"- [Security & GRC Notes]({NEWSLETTER_URL}): "
                "Email briefings combining active exploitation, governance shifts, and security radar."
            ),
            (
                "- [Security & GRC Notes LLM Context Index]"
                "(https://newsletter.ricomanifesto.com/llms.txt): "
                "Machine-readable context index for Security & GRC Notes."
            ),
            (
                f"- [SentryDigest RSS Feed]({digest_origin}feed.xml): "
                "Daily cybersecurity reporting feed supplying SentryInsight inputs."
            ),
            (
                f"- [GRCInsight Latest Report (Markdown)]({grc_origin}index.md): "
                "Governance, risk, and compliance intelligence report in Markdown."
            ),
            (
                f"- [GRCInsight Control-Area Trends (JSON)]({grc_origin}control-trends.json): "
                "30-day control-area source velocity, prior-window comparisons, "
                "and UTC coverage gaps from GRCInsight."
            ),
            (
                "- [SentrySearch LLM Context Index](https://sentrysearch.ricomanifesto.com/llms.txt): "
                "Defensive detection and threat-hunting query workspace for CVE investigation."
            ),
            (
                "- [RicoManifesto Portfolio Context Index](https://ricomanifesto.com/llms.txt): "
                "Maintainer portfolio index across public security engineering projects."
            ),
            "",
        ]
    )
    rendered = rewrite_public_urls("\n".join(lines))
    if "\u2014" in rendered:
        raise SiteBuildError("Generated llms.txt must not contain em-dashes")
    return rendered


def _generated_paths(root: Path) -> set[Path]:
    paths = {
        Path("index.html"),
        Path("current-findings.json"),
        Path("llms.txt"),
        Path("robots.txt"),
        Path("sitemap.xml"),
        Path("assets/site.css"),
        Path("assets/report.js"),
        Path("assets/vendor/dompurify.min.js"),
        Path("assets/vendor/DOMPURIFY-LICENSE.txt"),
        Path("reports/index.html"),
        Path("reports/index.json"),
        Path("reports/trends.json"),
    }
    reports_path = root / "reports"
    if reports_path.exists():
        paths.update(
            path.relative_to(root)
            for pattern in ("????-??-??.md", "????-??-??.html")
            for path in reports_path.glob(pattern)
        )
    return paths


def check_site(
    *, report_path: Path, output_path: Path, template_path: Path
) -> list[str]:
    """Return generated paths that are missing, stale, or unexpected."""
    with tempfile.TemporaryDirectory() as temp_dir:
        expected_root = Path(temp_dir) / "site"
        expected_reports = expected_root / "reports"
        expected_reports.mkdir(parents=True)
        current_reports = output_path / "reports"
        if current_reports.exists():
            for archived_path in current_reports.glob("????-??-??.md"):
                shutil.copy2(archived_path, expected_reports / archived_path.name)

        build_site(
            report_path=report_path,
            output_path=expected_root,
            template_path=template_path,
        )

        expected_paths = _generated_paths(expected_root)
        actual_paths = _generated_paths(output_path)
        differences: list[str] = []
        for relative_path in sorted(expected_paths | actual_paths):
            expected_path = expected_root / relative_path
            actual_path = output_path / relative_path
            if not expected_path.exists() or not actual_path.exists():
                differences.append(relative_path.as_posix())
                continue
            if expected_path.read_bytes() != actual_path.read_bytes():
                differences.append(relative_path.as_posix())
        return differences


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path, default=Path("index.md"))
    parser.add_argument("--output", type=Path, default=Path("."))
    parser.add_argument("--templates", type=Path, default=Path("site"))
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        differences = check_site(
            report_path=args.report,
            output_path=args.output,
            template_path=args.templates,
        )
        if differences:
            print("Generated site is stale:")
            for difference in differences:
                print(f"- {difference}")
            return 1
        print("Generated site is current")
        return 0
    build_site(
        report_path=args.report,
        output_path=args.output,
        template_path=args.templates,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
