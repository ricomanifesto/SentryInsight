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
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import quote, urlencode, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from markdown_it import MarkdownIt
from markdown_it.token import Token

from src.core.public_site import emitted_origin, rewrite_public_urls
from src.core.report_artifact import (
    Action,
    ExploitationStatus,
    Finding,
    ReportArtifact,
    ReportingReference,
    Severity,
    parse_report_artifact,
    slugify,
)
from src.core.reporting import reporting_key
from src.core.reporting_connections import (
    ReportConnections,
    collect_report_connections,
)
from src.core.version_state import VersionEvidenceStatus
from src.core.source_coverage import (
    coverage_html,
    coverage_notice_html,
    split_source_coverage,
)

PUBLIC_ROOT = emitted_origin("SentryInsight")
NEWSLETTER_URL = "https://newsletter.ricomanifesto.com/"
SENTRYSEARCH_URL = "https://sentrysearch.ricomanifesto.com/"
SENTRYSEARCH_GENERATE_URL = f"{SENTRYSEARCH_URL}generate"
LLMS_ARCHIVE_LIMIT = 10
SITE_CACHE_SCHEMA_VERSION = "site-build-v3"
SITE_CACHE_ENV_VAR = "SENTRYINSIGHT_SITE_CACHE_PATH"
DEFAULT_SITE_CACHE_PATH = REPO_ROOT / ".cache" / "site-build-v3.json"
CACHE_CODE_DEPENDENCIES = (
    Path(__file__),
    REPO_ROOT / "src" / "core" / "report_artifact.py",
    REPO_ROOT / "src" / "core" / "source_coverage.py",
    REPO_ROOT / "src" / "core" / "public_site.py",
    REPO_ROOT / "src" / "core" / "reporting.py",
    REPO_ROOT / "src" / "core" / "reporting_connections.py",
    REPO_ROOT / "src" / "core" / "heading_identity.py",
    REPO_ROOT / "src" / "core" / "source_review.py",
    REPO_ROOT / "src" / "core" / "version_state.py",
    REPO_ROOT / "contracts" / "reporting-connections-v1.json",
)
OPTIONAL_CACHE_DEPENDENCIES = (REPO_ROOT / "publication" / "site.json",)
CVE_TEXT_PATTERN = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)
# A trailing "— CVE-…" or "(CVE-…)" in a finding title repeats the linked CVE
# chips beside it, and the title sits inside a button where it cannot link.
TITLE_CVE_SUFFIX_PATTERN = re.compile(
    r"\s*(?:[—–-]\s*|\(\s*)"
    r"(CVE-\d{4}-\d{4,}(?:\s*(?:,|/|&|and)\s*CVE-\d{4}-\d{4,})*)"
    r"\s*\)?\s*$",
    re.IGNORECASE,
)
STRUCTURED_FINDING_FIELD_PATTERN = re.compile(
    r"^\*\*(Severity|Exploitation Status|Action|CVE IDs?|Reporting|Vendor Links|Affected Versions Status)\*\*:",
    re.IGNORECASE,
)
BADGE_LABELS = {
    "severity": {
        "critical": "Critical",
        "high": "High",
        "medium": "Medium",
        "low": "Low",
        "unknown": "Severity unknown",
    },
    "exploitation_status": {
        "active": "Exploited in the wild",
        "observed": "Exploitation observed",
        "potential": "Exploitable, no attacks seen",
        "not_observed": "No exploitation seen",
        "unknown": "Unconfirmed per CVE",
    },
    "action": {
        "patch": "Patch",
        "mitigate": "Mitigate",
        "investigate": "Investigate",
        "monitor": "Monitor",
        "none": "No action listed",
    },
}
# Plain-language meanings, matching the generation and evidence rules.
BADGE_DESCRIPTIONS = {
    "severity": {
        "critical": "The source rates it critical or gives a CVSS score of 9.0 or higher.",
        "high": "The source rates it high or gives a CVSS score from 7.0 to 8.9.",
        "medium": "The source rates it medium or gives a CVSS score from 4.0 to 6.9.",
        "low": "The source rates it low or gives a CVSS score below 4.0.",
        "unknown": "No source states a severity or CVSS score.",
    },
    "exploitation_status": {
        "active": "A source directly confirms attackers are exploiting this CVE.",
        "observed": "A source reports exploitation telemetry, but of limited scope.",
        "potential": "A proof of concept or likely risk exists, but no source confirms attacks.",
        "not_observed": "A source explicitly says exploitation has not been seen.",
        "unknown": (
            "Cited sources did not directly confirm in-the-wild attacks for this "
            "specific CVE; check Status and vendor advisories."
        ),
    },
    "action": {
        "patch": "A fix is available: apply it.",
        "mitigate": "A source gives a workaround to apply.",
        "investigate": "Check your environment for signs of compromise.",
        "monitor": "Watch for updates; no other action is supported yet.",
        "none": "The sources support no specific action.",
    },
}
LEGEND_HEADINGS = {
    "severity": "Severity",
    "exploitation_status": "Exploitation",
    "action": "Action",
}


class ArchiveEntry(TypedDict):
    report_date: str
    generated_at: str
    html_path: str
    markdown_path: str
    finding_count: int
    cve_count: int


class ArchiveConflictError(RuntimeError):
    """Raised when a dated immutable archive already contains other content."""


class SiteBuildError(RuntimeError):
    """Raised when safe static output cannot be produced."""


def _timestamp(value) -> str:
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _date_label(value) -> str:
    return f"{value.strftime('%A, %B')} {value.day}, {value.year}"


def _edition_label(value) -> str:
    return f"{value.strftime('%B')} {value.day}, {value.year}"


def _generated_label(value) -> str:
    utc_value = value.astimezone(timezone.utc)
    return f"{utc_value.strftime('%B')} {utc_value.day}, {utc_value.year} at {utc_value.strftime('%H:%M')} UTC"


def _strip_raw_html(tokens: list[Token]) -> None:
    for token in tokens:
        if token.type in {"html_inline", "html_block"}:
            token.content = ""
        if token.children:
            _strip_raw_html(token.children)


def _literal_single_asterisks(tokens: list[Token]) -> None:
    """Keep single ``*`` as text: reports quote password hashes and wildcards.

    Generated prose only uses ``**bold**`` labels. A lone asterisk such as
    ``"*"`` or ``*sshole`` otherwise pairs with a later one and italicizes,
    and drops, the text between them.
    """
    for token in tokens:
        if not token.children:
            continue
        for index, child in enumerate(token.children):
            if child.type in {"em_open", "em_close"} and child.markup == "*":
                text = Token("text", "", 0)
                text.content = "*"
                token.children[index] = text


def _display_title(finding: Finding) -> str:
    """Drop a trailing CVE suffix that only repeats the finding's CVE chips."""
    match = TITLE_CVE_SUFFIX_PATTERN.search(finding.title)
    if not match or not finding.cve_ids:
        return finding.title
    suffix_cves = {cve.upper() for cve in CVE_TEXT_PATTERN.findall(match.group(1))}
    if not suffix_cves <= set(finding.cve_ids):
        return finding.title
    return finding.title[: match.start()].rstrip() or finding.title


def _vendor_link_labels(urls) -> list[str]:
    """Label each vendor link by its host, numbering repeated hosts."""
    labels = []
    seen: dict[str, int] = {}
    for url in urls:
        host = urlsplit(url).hostname or "Vendor advisory"
        host = host.removeprefix("www.")
        seen[host] = seen.get(host, 0) + 1
        labels.append(host if seen[host] == 1 else f"{host} ({seen[host]})")
    return labels


def _link_cves(tokens: list[Token]) -> None:
    for token in tokens:
        if not token.children:
            continue
        linked_children: list[Token] = []
        link_depth = 0
        for child in token.children:
            if child.type == "link_open":
                link_depth += 1
                linked_children.append(child)
                continue
            if child.type == "link_close":
                link_depth = max(0, link_depth - 1)
                linked_children.append(child)
                continue
            if child.type != "text" or link_depth:
                linked_children.append(child)
                continue

            cursor = 0
            for match in CVE_TEXT_PATTERN.finditer(child.content):
                if match.start() > cursor:
                    before = Token("text", "", 0)
                    before.content = child.content[cursor : match.start()]
                    linked_children.append(before)
                cve = match.group(0).upper()
                link_open = Token("link_open", "a", 1)
                link_open.attrSet("href", f"https://nvd.nist.gov/vuln/detail/{cve}")
                link_open.attrSet("class", "cve-link")
                link_open.attrSet("target", "_blank")
                link_open.attrSet("rel", "noopener noreferrer")
                link_text = Token("text", "", 0)
                link_text.content = cve
                link_close = Token("link_close", "a", -1)
                linked_children.extend((link_open, link_text, link_close))
                cursor = match.end()
            if cursor:
                if cursor < len(child.content):
                    after = Token("text", "", 0)
                    after.content = child.content[cursor:]
                    linked_children.append(after)
            else:
                linked_children.append(child)
        token.children = linked_children


def _strip_structured_finding_fields(tokens: list[Token]) -> list[Token]:
    """Remove artifact-only fields after they have been parsed into metadata."""
    rendered_tokens: list[Token] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.type != "list_item_open":
            rendered_tokens.append(token)
            index += 1
            continue

        depth = 1
        end = index + 1
        while end < len(tokens) and depth:
            if tokens[end].type == "list_item_open":
                depth += 1
            elif tokens[end].type == "list_item_close":
                depth -= 1
            end += 1
        item_tokens = tokens[index:end]
        inline_text = " ".join(
            item.content for item in item_tokens if item.type == "inline"
        ).strip()
        if not STRUCTURED_FINDING_FIELD_PATTERN.match(inline_text):
            rendered_tokens.extend(item_tokens)
        index = end
    return rendered_tokens


def _controlled_html(content: str, *, block: bool = False) -> Token:
    token = Token("html_block" if block else "html_inline", "", 0)
    token.content = content
    return token


def _badge(dimension: str, value: str, *, extra_class: str = "") -> str:
    label = BADGE_LABELS[dimension][value]
    description = BADGE_DESCRIPTIONS[dimension][value]
    class_name = dimension.replace("_", "-")
    classes = f"{extra_class} badge badge-{class_name}".strip()
    return (
        f'<span class="{classes}" data-value="{html.escape(value)}" '
        f'title="{html.escape(description)}">'
        f"{html.escape(label)}</span>"
    )


def _triage_summary_html(findings: Sequence[Finding]) -> str:
    """Compact scannable triage table rendered above the finding details."""
    if not findings:
        return ""
    rows = []
    for finding in findings:
        title = html.escape(_display_title(finding))
        slug = html.escape(finding.slug)
        if finding.cve_ids:
            cves = ", ".join(
                f'<span class="triage-cve">{html.escape(cve)}</span>'
                for cve in finding.cve_ids
            )
        else:
            cves = '<span class="triage-cve-none">None listed</span>'
        severity = _badge(
            "severity", finding.severity.value, extra_class="triage-badge"
        )
        exploitation = _badge(
            "exploitation_status",
            finding.exploitation_status.value,
            extra_class="triage-badge",
        )
        action = _badge("action", finding.action.value, extra_class="triage-badge")
        rows.append(
            "<tr>"
            f'<td class="triage-cell-finding">'
            f'<a class="triage-finding-link" href="#{slug}">{title}</a></td>'
            f'<td class="triage-cell-cves">{cves}</td>'
            f'<td class="triage-cell-badge">{severity}</td>'
            f'<td class="triage-cell-badge">{exploitation}</td>'
            f'<td class="triage-cell-badge">{action}</td>'
            "</tr>"
        )
    return (
        '<div class="triage-summary" role="region" aria-label="Findings triage summary">'
        '<p class="triage-summary-kicker">Findings at a glance</p>'
        '<div class="triage-table-scroll">'
        '<table class="triage-table" aria-label="Findings at a glance">'
        "<thead><tr>"
        '<th scope="col">Finding</th>'
        '<th scope="col">CVEs</th>'
        '<th scope="col">Severity</th>'
        '<th scope="col">Exploitation</th>'
        '<th scope="col">Action</th>'
        "</tr></thead>"
        f"<tbody>{''.join(rows)}</tbody>"
        "</table></div></div>\n"
    )


def _badge_legend_html() -> str:
    """A visible key: badge tooltips are unavailable on touch devices."""
    groups = []
    for dimension, heading in LEGEND_HEADINGS.items():
        class_name = dimension.replace("_", "-")
        rows = "".join(
            f'<dt><span class="badge-key badge badge-{class_name}" data-value="{html.escape(value)}">'
            f"{html.escape(label)}</span></dt>"
            f"<dd>{html.escape(BADGE_DESCRIPTIONS[dimension][value])}</dd>"
            for value, label in BADGE_LABELS[dimension].items()
        )
        groups.append(
            f'<div class="badge-legend-group"><p class="badge-legend-heading">{html.escape(heading)}</p>'
            f"<dl>{rows}</dl></div>"
        )
    return (
        '<details class="badge-legend"><summary>What the labels mean</summary>'
        '<div class="badge-legend-body">' + "".join(groups) + "</div></details>\n"
    )


def _finding_heading_html(
    finding: Finding, claimed_cves: set[str], heading_ids: set[str]
) -> str:
    badges = "".join(
        (
            _badge("severity", finding.severity.value),
            _badge("exploitation_status", finding.exploitation_status.value),
            _badge("action", finding.action.value),
        )
    )
    cves = "".join(
        f'<a class="cve-chip" href="https://nvd.nist.gov/vuln/detail/{html.escape(cve)}" '
        f'target="_blank" rel="noopener noreferrer">{html.escape(cve)}</a>'
        for cve in finding.cve_ids
    )
    cve_group = f'<span class="cve-list">{cves}</span>' if cves else ""
    handoff_cves = [cve for cve in finding.cve_ids if cve not in claimed_cves]
    claimed_cves.update(handoff_cves)
    cve_handoff_targets = "".join(
        f'<span id="{html.escape(cve.lower())}" class="cve-handoff-target" '
        'aria-hidden="true"></span>'
        for cve in handoff_cves
    )
    # Keep links copied while a report used CVE-only headings. Existing real
    # headings own their IDs; shared CVEs get only one fallback alias.
    cve_handoff_targets += "".join(
        f'<span id="finding-{html.escape(cve.lower())}" class="cve-handoff-target" '
        'aria-hidden="true"></span>'
        for cve in handoff_cves
        if f"finding-{cve.lower()}" not in heading_ids
    )
    title = html.escape(_display_title(finding))
    heading_id = html.escape(finding.slug)
    return (
        f"{cve_handoff_targets}"
        f'<button type="button" class="finding-disclosure" aria-expanded="true" '
        f'aria-controls="{heading_id}-details">'
        '<span class="disclosure-icon" aria-hidden="true">−</span>'
        f'<span class="finding-title">{title}</span>'
        "</button>"
        '<span class="finding-supporting">'
        f'<span class="badge-list" aria-label="Finding classification">{badges}</span>'
        f"{cve_group}"
        f'<a class="heading-anchor" href="#{heading_id}" '
        f'aria-label="Copy link to {title}">#</a>'
        "</span>"
    )


def _sentrysearch_handoff_url(
    *, cve: str, canonical_url: str, report_title: str
) -> str:
    query = urlencode(
        [
            ("target", cve.upper()),
            ("seed_source", "sentryinsight"),
            ("seed_url", canonical_url),
            ("seed_title", report_title),
        ],
        quote_via=quote,
    )
    return f"{SENTRYSEARCH_GENERATE_URL}?{query}"


def _cve_handoff_html(
    finding: Finding, *, canonical_url: str, report_title: str
) -> str:
    cves = list(dict.fromkeys(finding.cve_ids))
    if not cves:
        return ""
    links = "".join(
        f'<a class="cve-handoff-link" href="'
        f'{html.escape(_sentrysearch_handoff_url(cve=cve, canonical_url=canonical_url, report_title=report_title))}" '
        'target="_blank" rel="noopener noreferrer" '
        f'aria-label="Investigate {html.escape(cve)} in SentrySearch">'
        f"Investigate {html.escape(cve)} in SentrySearch</a>"
        for cve in cves
    )
    return (
        '<div class="cve-handoff-actions" role="group" '
        f'aria-label="Investigate CVEs for {html.escape(finding.title)} in SentrySearch">'
        '<strong class="cve-handoff-heading">Detection handoff</strong>'
        f'<div class="cve-handoff-links">{links}</div>'
        "</div>"
    )


def _finding_reporting_html(
    finding: Finding,
    digest_issue_url: str | None,
    history: str = "",
    *,
    canonical_url: str = PUBLIC_ROOT,
    report_title: str = "SentryInsight Exploitation Report",
) -> str:
    version_notice = (
        '<p class="vendor-guidance"><strong>Affected versions unresolved.</strong> '
        "Review the linked reporting before inferring an affected version range.</p>"
        if finding.affected_versions_status == VersionEvidenceStatus.UNRESOLVED
        else ""
    )
    vendor = ""
    if finding.vendor_links:
        links = ", ".join(
            f'<a href="{html.escape(url)}" target="_blank" rel="noopener noreferrer">'
            f"{html.escape(label)}</a>"
            for url, label in zip(
                finding.vendor_links, _vendor_link_labels(finding.vendor_links)
            )
        )
        vendor = (
            f'<p class="vendor-guidance"><strong>Vendor guidance:</strong> {links}</p>'
        )
    elif finding.affected_versions is not None:
        vendor = '<p class="vendor-guidance"><strong>Vendor guidance:</strong> Not stated in supplied sources.</p>'
    handoff = _cve_handoff_html(
        finding, canonical_url=canonical_url, report_title=report_title
    )
    if not finding.reporting or not digest_issue_url:
        return version_notice + vendor + handoff + history
    items = []
    for reference in finding.reporting:
        label = f"{reference.publisher} — {reference.title}"
        digest_url = f"{digest_issue_url}#{reference.digest_fragment}"
        items.append(
            "<li>"
            f'<a class="reporting-source" href="{html.escape(reference.url)}" '
            f'target="_blank" rel="noopener noreferrer">{html.escape(label)}</a>'
            '<span aria-hidden="true"> · </span>'
            f'<a class="reporting-context" href="{html.escape(digest_url)}">'
            "Digest context</a>"
            "</li>"
        )
    return (
        f'<aside class="finding-reporting" aria-label="Reporting for {html.escape(finding.title)}">'
        "<strong>Reporting</strong><ul>"
        + "".join(items)
        + "</ul>"
        + version_notice
        + vendor
        + handoff
        + history
        + "</aside>\n"
    )


def _enhance_finding_tokens(
    tokens: list[Token],
    findings: dict[str, Finding],
    digest_issue_url: str | None,
    finding_notes: dict[str, str] | None = None,
    *,
    canonical_url: str = PUBLIC_ROOT,
    report_title: str = "SentryInsight Exploitation Report",
) -> list[Token]:
    """Build disclosure controls and classification into the initial HTML."""
    enhanced: list[Token] = []
    finding_body_open = False
    claimed_cves: set[str] = set()
    heading_ids = {
        heading_id
        for token in tokens
        if token.type == "heading_open"
        and isinstance(heading_id := token.attrGet("id"), str)
    }
    legend_emitted = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if (
            finding_body_open
            and token.type == "heading_open"
            and token.tag in {"h2", "h3"}
        ):
            enhanced.append(_controlled_html("</div>\n", block=True))
            finding_body_open = False

        if token.type == "heading_open" and token.tag == "h3":
            inline = tokens[index + 1]
            finding = findings.get(slugify(inline.content.strip()))
            if finding is not None:
                if not legend_emitted:
                    triage_html = _triage_summary_html(tuple(findings.values()))
                    if triage_html:
                        enhanced.append(_controlled_html(triage_html, block=True))
                    enhanced.append(_controlled_html(_badge_legend_html(), block=True))
                    legend_emitted = True
                token.attrSet("class", "finding-heading")
                token.attrSet("data-expanded", "true")
                enhanced.extend(
                    (
                        token,
                        _controlled_html(
                            _finding_heading_html(finding, claimed_cves, heading_ids)
                        ),
                        tokens[index + 2],
                        _controlled_html(
                            f'<div id="{html.escape(finding.slug)}-details" '
                            'class="finding-body">\n',
                            block=True,
                        ),
                        _controlled_html(
                            _finding_reporting_html(
                                finding,
                                digest_issue_url,
                                (finding_notes or {}).get(finding.slug, ""),
                                canonical_url=canonical_url,
                                report_title=report_title,
                            ),
                            block=True,
                        ),
                    )
                )
                finding_body_open = True
                index += 3
                continue

        enhanced.append(token)
        index += 1

    if finding_body_open:
        enhanced.append(_controlled_html("</div>\n", block=True))
    return enhanced


def _heading_entries(tokens: list[Token]) -> list[tuple[int, str, str]]:
    entries: list[tuple[int, str, str]] = []
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or token.tag not in {"h2", "h3"}:
            continue
        inline = tokens[index + 1]
        title = inline.content.strip()
        entries.append((int(token.tag[1]), title, slugify(title)))
    return entries


def _without_source_title(tokens: list[Token]) -> list[Token]:
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or token.tag != "h1":
            continue
        if (
            index + 2 < len(tokens)
            and tokens[index + 1].type == "inline"
            and tokens[index + 2].type == "heading_close"
        ):
            return tokens[:index] + tokens[index + 3 :]
    return tokens


def _render_markdown(
    artifact: ReportArtifact,
    finding_notes: dict[str, str] | None = None,
    about_items: list[str] | None = None,
    *,
    canonical_url: str = PUBLIC_ROOT,
    report_title: str | None = None,
    connections: _ConnectionsView | None = None,
) -> tuple[str, list[tuple[int, str, str]], str]:
    resolved_title = (
        report_title
        if report_title is not None
        else f"SentryInsight report for {_date_label(artifact.report_date)}"
    )
    markdown = MarkdownIt("commonmark", {"html": True})
    body = (
        split_source_coverage(artifact.body, artifact.source_coverage)
        if artifact.source_coverage is not None
        else artifact.body
    )
    tokens = markdown.parse(body)
    _strip_raw_html(tokens)
    tokens = _strip_structured_finding_fields(tokens)
    _literal_single_asterisks(tokens)
    _link_cves(tokens)
    tokens = _without_source_title(tokens)

    findings = {finding.slug: finding for finding in artifact.findings}
    heading_entries = [
        (
            level,
            _display_title(findings[slug]) if slug in findings else title,
            slug,
        )
        for level, title, slug in _heading_entries(tokens)
    ]
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or token.tag not in {"h2", "h3"}:
            continue
        title = tokens[index + 1].content.strip()
        heading_slug = slugify(title)
        token.attrSet("id", heading_slug)
        finding = findings.get(heading_slug)
        if finding is not None:
            token.attrSet("data-severity", finding.severity.value)
            token.attrSet("data-exploitation-status", finding.exploitation_status.value)
            token.attrSet("data-action", finding.action.value)
            if finding.cve_ids:
                token.attrSet("data-cves", ",".join(finding.cve_ids))

    tokens = _enhance_finding_tokens(
        tokens,
        findings,
        artifact.digest_issue_url,
        finding_notes,
        canonical_url=canonical_url,
        report_title=resolved_title,
    )

    rendered = markdown.renderer.render(tokens, markdown.options, {})
    _reject_active_content(rendered)
    coverage = (
        coverage_html(
            artifact.source_coverage,
            source_connections=(
                connections.report_connections.connections_by_source
                if connections is not None
                else None
            ),
            epistemic_disclosure=(
                connections.report_connections.epistemic_disclosure
                if connections is not None
                else None
            ),
            reference_date=artifact.report_date,
        )
        if artifact.source_coverage is not None
        else ""
    )
    # About this report closes the report, before Source Coverage and Review
    # where that exists, so the coverage notice sits directly above it.
    about_id = _unique_id(
        "about-this-report",
        set(re.findall(r'id="([^"]+)"', rendered + coverage)) | TEMPLATE_IDS,
    )
    about = (
        f'<section class="about-report" aria-labelledby="{about_id}">'
        f'<h2 id="{about_id}">About this report</h2>\n'
        + "\n".join(about_items or [])
        + "\n</section>\n"
    )
    _reject_active_content(about)
    rendered += about
    heading_entries.append((2, "About this report", about_id))
    if coverage:
        rendered += coverage
        heading_entries.append(
            (2, "Source Coverage and Review", "source-coverage-and-review")
        )
    return rendered, heading_entries, about_id


# IDs the report page template owns; the About section never reuses them.
TEMPLATE_IDS = {
    "exploitation-report",
    "report-content",
    "report-age",
    "handoff-status",
    "theme-toggle",
    "copy-toast",
    "report-metadata",
}


def _unique_id(candidate: str, taken: set[str]) -> str:
    if candidate not in taken:
        return candidate
    index = 2
    while f"{candidate}-{index}" in taken:
        index += 1
    return f"{candidate}-{index}"


def _method_html(digest_issue_url: str) -> str:
    """The method statement, word for word as the page has always carried it."""
    return (
        '<aside class="report-method" aria-label="How this report is made">\n'
        "    <strong>AI-assisted defensive triage.</strong>\n"
        "    <span>Built from cybersecurity reporting retained in the "
        f'<a href="{html.escape(digest_issue_url)}">Sentry Digest issue for this report date</a>. '
        "Verify NVD and vendor guidance before action.</span>\n"
        "  </aside>"
    )


def _footer_portfolio_nav_html() -> str:
    """Render subtle newsletter discovery and sibling-surface links for the live footer."""
    digest_origin = emitted_origin("SentryDigest")
    grc_origin = emitted_origin("GRCInsight")
    separator = '<span aria-hidden="true"> · </span>'
    links = separator.join(
        (
            f'<a class="footer-newsletter" href="{html.escape(NEWSLETTER_URL)}">'
            'Email briefing <span aria-hidden="true">→</span> Security &amp; GRC Notes</a>',
            f'<a href="{html.escape(digest_origin)}">SentryDigest</a>',
            f'<a href="{html.escape(grc_origin)}">GRCInsight</a>',
            f'<a href="{html.escape(SENTRYSEARCH_URL)}">SentrySearch</a>',
            '<a href="https://ricomanifesto.com/">ricomanifesto.com</a>',
        )
    )
    rendered = (
        '\n    <nav class="site-footer-surfaces" aria-label="Related portfolio surfaces">'
        f"<p>{links}</p>"
        "</nav>"
    )
    _reject_active_content(rendered)
    return rendered


def _reject_active_content(rendered: str) -> None:
    lowered = rendered.casefold()
    forbidden = ("<script", "<iframe", "<object", "<embed", "onerror=", "onclick=")
    if any(value in lowered for value in forbidden) or re.search(
        r"href\s*=\s*['\"]\s*javascript:", rendered, re.IGNORECASE
    ):
        raise SiteBuildError("Rendered report contains active content")


# CVE reporting history. The corpus is the retained archive plus the current
# report: one report per date, the last published that day. An observation is
# the first finding in a report that lists a CVE, which is the finding that
# owns that report's #cve-<id> anchor. History describes what dated reports
# said; it never claims that anything about the vulnerability itself changed.
HISTORY_INLINE_DATES = 5
LABEL_DIMENSIONS = ("severity", "exploitation_status", "action")


@dataclass(frozen=True)
class _Observation:
    report_date: date
    schema_version: int
    finding: Finding


@dataclass(frozen=True)
class _HistoryView:
    summary_html: str
    finding_notes: dict[str, str]
    archive_html: str


@dataclass(frozen=True)
class _ConnectionsView:
    report_connections: ReportConnections
    summary_html: str
    archive_html: str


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
            f'<li id="history-{anchor}"><b>{html.escape(cve)}</b>: '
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
        + (f'<ul class="cve-history-list">{"".join(items)}</ul>' if items else "")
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


def _toc(entries: list[tuple[int, str, str]]) -> str:
    links = []
    for level, title, heading_slug in entries:
        class_name = "section-link" if level == 2 else "finding-link"
        links.append(
            f'<a class="{class_name}" href="#{html.escape(heading_slug)}">'
            f"{html.escape(title)}</a>"
        )
    return "".join(links)


def _finding_json(finding: Finding) -> dict[str, object]:
    value = asdict(finding)
    value["severity"] = finding.severity.value
    value["exploitation_status"] = finding.exploitation_status.value
    value["action"] = finding.action.value
    value["cve_ids"] = list(finding.cve_ids)
    if finding.affected_versions_status is None:
        value.pop("affected_versions_status")
    else:
        value["affected_versions_status"] = finding.affected_versions_status.value
    return value


def _report_shape(artifact: ReportArtifact) -> tuple[int, int, str]:
    finding_count = len(artifact.findings)
    complete_cve_count = len(
        {cve for finding in artifact.findings for cve in finding.cve_ids}
    )
    finding_label = "finding" if finding_count == 1 else "findings"
    cve_label = "CVE" if complete_cve_count == 1 else "CVEs"
    return (
        finding_count,
        complete_cve_count,
        f"{finding_count} {finding_label} · {complete_cve_count} {cve_label}",
    )


def _current_findings_manifest(artifact: ReportArtifact) -> dict[str, object]:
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
    }


def _template(path: Path, values: dict[str, str]) -> str:
    rendered = path.read_text()
    for key, value in values.items():
        rendered = rendered.replace("{{" + key + "}}", value)
    unresolved = re.findall(r"{{[A-Z0-9_]+}}", rendered)
    if unresolved:
        raise SiteBuildError(f"Unresolved template values: {', '.join(unresolved)}")
    return rewrite_public_urls(rendered)


def _render_report_page(
    artifact: ReportArtifact,
    *,
    template_path: Path,
    asset_version: str,
    root_prefix: str,
    markdown_path: str,
    canonical_url: str,
    relative_age: bool,
    history: _HistoryView | None = None,
    connections: _ConnectionsView | None = None,
) -> str:
    digest_issue_url = artifact.digest_issue_url or emitted_origin("SentryDigest")
    # Page-level material closes the report instead of preceding it, in order:
    # the method, the archive comparison, unresolved versions, source coverage.
    about_items = [_method_html(digest_issue_url)]
    if history is not None and history.summary_html:
        about_items.append(history.summary_html)
    if artifact.unresolved_version_count:
        count = artifact.unresolved_version_count
        subject = "1 finding has" if count == 1 else f"{count} findings have"
        about_items.append(
            f'<p class="vendor-guidance" role="note"><strong>{subject} unresolved affected-version evidence.</strong> '
            "Review each finding’s linked reporting before inferring version ranges.</p>"
        )
    if artifact.source_coverage is not None:
        about_items.append(coverage_notice_html(artifact.source_coverage))
    if connections is not None and connections.summary_html:
        about_items.append(connections.summary_html)
    page_title = f"SentryInsight report for {_date_label(artifact.report_date)}"
    alternate_markdown_href = (
        "/index.md"
        if markdown_path == "index.md"
        else f"/reports/{markdown_path.removeprefix('reports/')}"
    )
    report_html, headings, about_id = _render_markdown(
        artifact,
        history.finding_notes if history else None,
        about_items,
        canonical_url=canonical_url,
        report_title=page_title,
        connections=connections,
    )
    finding_count, complete_cve_count, report_shape = _report_shape(artifact)
    metadata: dict[str, object] = {
        "schema_version": artifact.schema_version,
        "report_date": artifact.report_date.isoformat(),
        "generated_at": _timestamp(artifact.generated_at),
        "finding_count": finding_count,
        "complete_cve_count": complete_cve_count,
        "digest_issue_url": artifact.digest_issue_url,
        "findings": [_finding_json(finding) for finding in artifact.findings],
    }
    if artifact.schema_version >= 4:
        metadata["unresolved_version_count"] = artifact.unresolved_version_count
    if artifact.source_coverage is not None:
        metadata["source_coverage"] = artifact.source_coverage
    toc = _toc(headings)
    identity = {
        "@context": "https://schema.org",
        "@type": "WebSite",
        "name": "SentryInsight",
        "url": canonical_url,
        "description": "Current exploitation intelligence for rapid defensive triage.",
        "datePublished": artifact.report_date.isoformat(),
        "dateModified": _timestamp(artifact.generated_at),
        "author": {
            "@type": "Person",
            "name": "Michael Rico",
            "url": "https://ricomanifesto.com/",
        },
        "sameAs": "https://github.com/ricomanifesto/SentryInsight",
    }
    return _template(
        template_path / "report.html",
        {
            "PAGE_TITLE": page_title,
            "CANONICAL_URL": canonical_url,
            "ALTERNATE_MARKDOWN_HREF": alternate_markdown_href,
            "ROOT_PREFIX": root_prefix,
            "MARKDOWN_PATH": markdown_path,
            "ASSET_VERSION": asset_version,
            "REPORT_DATE_ISO": artifact.report_date.isoformat(),
            "REPORT_EDITION_LABEL": _edition_label(artifact.report_date),
            "GENERATED_AT_ISO": _timestamp(artifact.generated_at),
            "GENERATED_AT_LABEL": _generated_label(artifact.generated_at),
            "REPORT_AGE_SUFFIX": (
                '<span id="report-age"></span>'
                if relative_age
                else '<span class="report-frozen"> · Archived snapshot</span>'
            ),
            "REPORT_SHAPE": report_shape,
            "ABOUT_ID": about_id,
            "THEME_BOOTSTRAP": (template_path / "theme-bootstrap.js")
            .read_text()
            .strip(),
            "DESKTOP_TOC": toc,
            "MOBILE_TOC": toc,
            "REPORT_HTML": report_html,
            "FOOTER_PORTFOLIO_NAV": (
                _footer_portfolio_nav_html() if relative_age else ""
            ),
            "REPORT_JSON": (
                json.dumps(metadata, separators=(",", ":"))
                .replace("&", "\\u0026")
                .replace("<", "\\u003c")
                .replace(">", "\\u003e")
                if artifact.source_coverage is not None
                else html.escape(
                    json.dumps(metadata, separators=(",", ":")), quote=False
                ).replace("</", "<\\/")
            ),
            "REPORT_IDENTITY_JSON": json.dumps(identity, separators=(",", ":")).replace(
                "</", "<\\/"
            ),
        },
    )


def _write_immutable(path: Path, content: str) -> None:
    if path.exists():
        if path.read_text() != content:
            raise ArchiveConflictError(
                f"Refusing to overwrite dated archive {path.stem} with different content"
            )
        return
    path.write_text(content)


def archive_previous_report(
    *, current_source: str, next_report: ReportArtifact, reports_path: Path
) -> None:
    """Archive the prior current report only when the report date advances."""
    current_report = parse_report_artifact(current_source)
    if next_report.report_date < current_report.report_date:
        raise ArchiveConflictError(
            "Refusing to publish a report older than the current report: "
            f"{next_report.report_date.isoformat()} < {current_report.report_date.isoformat()}"
        )
    if next_report.report_date == current_report.report_date:
        return

    reports_path.mkdir(parents=True, exist_ok=True)
    archived_path = reports_path / f"{current_report.report_date.isoformat()}.md"
    _write_immutable(archived_path, current_source)


def _archive_entry(artifact: ReportArtifact) -> ArchiveEntry:
    finding_count, complete_cve_count, _report_shape_label = _report_shape(artifact)
    return {
        "report_date": artifact.report_date.isoformat(),
        "generated_at": _timestamp(artifact.generated_at),
        "html_path": f"{artifact.report_date.isoformat()}.html",
        "markdown_path": f"{artifact.report_date.isoformat()}.md",
        "finding_count": finding_count,
        "cve_count": complete_cve_count,
    }


def _archive_items(entries: list[ArchiveEntry]) -> str:
    if not entries:
        return '<li class="archive-empty">No archived reports yet.</li>'
    items = []
    for entry in entries:
        report_date = str(entry["report_date"])
        findings = entry["finding_count"]
        cves = entry["cve_count"]
        finding_label = "finding" if findings == 1 else "findings"
        cve_label = "CVE" if cves == 1 else "CVEs"
        items.append(
            "<li><article>"
            f'<h2><a href="{html.escape(str(entry["html_path"]))}">Report for {html.escape(report_date)}</a></h2>'
            f"<p>{findings} {finding_label} · {cves} {cve_label}</p>"
            f'<p><a href="{html.escape(str(entry["markdown_path"]))}">Source Markdown</a></p>'
            "</article></li>"
        )
    return "".join(items)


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
    for path in CACHE_CODE_DEPENDENCIES:
        _update_hash_field(digest, f"code:{path.name}", path.read_bytes())
    for path in OPTIONAL_CACHE_DEPENDENCIES:
        data = path.read_bytes() if path.is_file() else b""
        _update_hash_field(digest, f"opt:{path.name}", data)
    _update_hash_field(
        digest, "template:report.html", (template_path / "report.html").read_bytes()
    )
    _update_hash_field(
        digest,
        "template:theme-bootstrap.js",
        (template_path / "theme-bootstrap.js").read_bytes(),
    )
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


def _load_site_cache(cache_path: Path | None) -> tuple[dict[str, Any], bool]:
    """Return cached entries and whether the cache file should be rewritten."""
    if cache_path is None:
        return {}, False
    if not cache_path.exists():
        return {}, True
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, True
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != SITE_CACHE_SCHEMA_VERSION
        or not isinstance(payload.get("entries"), dict)
    ):
        return {}, True
    return payload["entries"], False


def _write_site_cache(cache_path: Path | None, entries: dict[str, Any]) -> None:
    """Atomically write active cache entries; degrade silently on I/O errors."""
    if cache_path is None:
        return
    temp_path: Path | None = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": SITE_CACHE_SCHEMA_VERSION,
            "entries": entries,
        }
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f".{cache_path.name}.",
            suffix=".tmp",
            dir=cache_path.parent,
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(encoded)
        os.replace(temp_path, cache_path)
        temp_path = None
    except OSError:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def build_site(*, report_path: Path, output_path: Path, template_path: Path) -> None:
    """Build the latest report plus generated, dated archive projections."""
    artifact = parse_report_artifact(report_path.read_text())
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
    loaded_entries, cache_needs_rewrite = _load_site_cache(cache_path)
    base_digest: str | None = None
    if cache_path is not None:
        try:
            base_digest = _archive_cache_base_digest(
                template_path=template_path, asset_version=asset_version
            )
        except OSError:
            base_digest = None

    archived_artifacts: list[ReportArtifact] = []
    archived_pages: list[tuple[ReportArtifact, str]] = []
    active_cache_entries: dict[str, Any] = {}
    cache_mutated = False
    for archived_path in sorted(reports_path.glob("????-??-??.md"), reverse=True):
        source_bytes = archived_path.read_bytes()
        expected_stem = archived_path.stem
        lookup_key: str | None = None
        cached_result: tuple[ReportArtifact, str] | None = None
        if base_digest is not None:
            lookup_key = _archive_cache_key(
                base_digest=base_digest,
                root_prefix="../",
                markdown_path=f"{expected_stem}.md",
                canonical_url=f"{PUBLIC_ROOT}reports/{expected_stem}.html",
                relative_age=False,
                source_bytes=source_bytes,
            )
            cached_result = _deserialize_archive_entry(loaded_entries.get(lookup_key))
            if (
                cached_result is not None
                and cached_result[0].report_date.isoformat() != expected_stem
            ):
                cached_result = None

        if cached_result is not None and lookup_key is not None:
            archived, dated_html = cached_result
            active_cache_entries[lookup_key] = loaded_entries[lookup_key]
        else:
            archived = parse_report_artifact(archived_path.read_text())
            markdown_path = f"{archived.report_date.isoformat()}.md"
            canonical_url = (
                f"{PUBLIC_ROOT}reports/{archived.report_date.isoformat()}.html"
            )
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
                active_cache_entries[store_key] = _serialize_archive_entry(
                    archived, dated_html
                )
                cache_mutated = True

        archived_artifacts.append(archived)
        archived_pages.append((archived, dated_html))

    if cache_path is not None and base_digest is not None:
        if (
            cache_needs_rewrite
            or cache_mutated
            or set(loaded_entries) != set(active_cache_entries)
        ):
            _write_site_cache(cache_path, active_cache_entries)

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

    for archived, dated_html in archived_pages:
        dated_path = reports_path / f"{archived.report_date.isoformat()}.html"
        if dated_path.exists() and dated_path.read_text() == dated_html:
            continue
        dated_path.write_text(dated_html)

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
    (output_path / "index.html").write_text(latest_html)
    (output_path / "current-findings.json").write_text(
        json.dumps(_current_findings_manifest(artifact), indent=2, sort_keys=False)
        + "\n"
    )

    entries = [_archive_entry(archived) for archived in archived_artifacts]
    manifest = {"schema_version": 1, "reports": entries}
    (reports_path / "index.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=False) + "\n"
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
            "ARCHIVE_ITEMS": _archive_items(entries),
            "CVE_HISTORY": history.archive_html if history is not None else "",
            "SOURCE_CONNECTIONS": (
                connections.archive_html if connections is not None else ""
            ),
            "THEME_BOOTSTRAP": theme_bootstrap.strip(),
            "ARCHIVE_IDENTITY_JSON": json.dumps(
                {
                    "@context": "https://schema.org",
                    "@type": "CollectionPage",
                    "name": "SentryInsight Report Archive",
                    "url": f"{PUBLIC_ROOT}reports/",
                    "description": "Dated SentryInsight exploitation intelligence reports.",
                    "author": {
                        "@type": "Person",
                        "name": "Michael Rico",
                        "url": "https://ricomanifesto.com/",
                    },
                },
                separators=(",", ":"),
            ).replace("</", "<\\/"),
        },
    )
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
                f"- [SentryDigest RSS Feed]({digest_origin}feed.xml): "
                "Daily cybersecurity reporting feed supplying SentryInsight inputs."
            ),
            (
                f"- [GRCInsight Latest Report (Markdown)]({grc_origin}index.md): "
                "Governance, risk, and compliance intelligence report in Markdown."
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
        Path("sitemap.xml"),
        Path("assets/site.css"),
        Path("assets/report.js"),
        Path("assets/vendor/dompurify.min.js"),
        Path("assets/vendor/DOMPURIFY-LICENSE.txt"),
        Path("reports/index.html"),
        Path("reports/index.json"),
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
