"""Render a parsed report and optional archive context as safe static HTML."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import timezone
import html
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token

from .finding_evidence import (
    FindingSourceStance,
    STANCE_CONFLICTING_CLAIMS,
    STANCE_CORROBORATED_INDEPENDENT,
    SourceStanceQuote,
)
from .public_site import emitted_origin, rewrite_public_urls
from .report_artifact import Finding, ReportArtifact, slugify
from .reporting import ReportingGroundingError, normalize_reporting_url
from .reporting_connections import ReportConnections
from .source_coverage import coverage_html, coverage_notice_html, split_source_coverage
from .version_state import VersionEvidenceStatus

PUBLIC_ROOT = emitted_origin("SentryInsight")
NEWSLETTER_URL = "https://newsletter.ricomanifesto.com/"
SENTRYSEARCH_URL = "https://sentrysearch.ricomanifesto.com/"
SENTRYSEARCH_GENERATE_URL = f"{SENTRYSEARCH_URL}generate"
CANONICAL_AUTHOR_JSON_LD: dict[str, object] = {
    "@type": "Person",
    "@id": "https://ricomanifesto.com/#michael-rico",
    "name": "Michael Rico",
    "url": "https://ricomanifesto.com/",
    "sameAs": [
        "https://github.com/ricomanifesto",
        "https://www.linkedin.com/in/ricomanifesto",
        "https://x.com/ricomanifesto",
    ],
}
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


class SiteBuildError(RuntimeError):
    """Raised when safe static output cannot be produced."""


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


STANCE_LABELS = {
    "corroborated_independent": "Independent corroboration",
    "single_or_echo_source": "Single or echo source",
    "conflicting_claims": "Conflicting source claims",
}
REPORTING_FRAGMENT_PATTERN = re.compile(r"^#reporting-[0-9a-f]{12}$")


def _validated_digest_issue_url(digest_issue_url: str | None) -> str | None:
    if digest_issue_url is None:
        return None
    if not isinstance(digest_issue_url, str) or not digest_issue_url.strip():
        raise SiteBuildError("Invalid digest_issue_url for stance rendering")
    try:
        return normalize_reporting_url(digest_issue_url)
    except ReportingGroundingError as exc:
        raise SiteBuildError("Invalid digest_issue_url for stance rendering") from exc


def _stance_quote_items_html(
    claims: Sequence[SourceStanceQuote], normalized_digest_url: str | None
) -> str:
    items: list[str] = []
    for claim in claims:
        fragment = claim.reporting_fragment
        if not isinstance(fragment, str) or not REPORTING_FRAGMENT_PATTERN.fullmatch(
            fragment
        ):
            raise SiteBuildError("Invalid reporting_fragment for stance rendering")
        href = (
            f"{normalized_digest_url}{fragment}" if normalized_digest_url else fragment
        )
        items.append(
            '<li class="stance-claim-item">'
            f'<span class="stance-claim-publisher">{html.escape(claim.publisher)}</span>'
            '<span aria-hidden="true"> · </span>'
            f'<a class="stance-claim-fragment" href="{html.escape(href)}" '
            f'title="Digest context for {html.escape(claim.publisher)}">'
            "Digest context</a>"
            f'<blockquote class="stance-claim-quote">{html.escape(claim.quote)}</blockquote>'
            "</li>"
        )
    return "".join(items)


def finding_stance_html(
    stance: FindingSourceStance,
    *,
    digest_issue_url: str | None = None,
) -> str:
    """Render an additive, XSS-safe corroboration or conflict-stance block."""
    classification = stance.classification
    if not isinstance(classification, str) or classification not in STANCE_LABELS:
        raise SiteBuildError("Invalid stance classification for rendering")
    if (
        type(stance.independent_source_count) is not int
        or stance.independent_source_count < 0
    ):
        raise SiteBuildError("Invalid independent_source_count for stance rendering")
    normalized_digest_url = _validated_digest_issue_url(digest_issue_url)
    label = STANCE_LABELS[classification]
    if classification == STANCE_CONFLICTING_CLAIMS:
        affirmative = _stance_quote_items_html(
            stance.affirmative_claims, normalized_digest_url
        )
        contradicting = _stance_quote_items_html(
            stance.contradicting_claims, normalized_digest_url
        )
        body = (
            '<div class="stance-conflict-comparison">'
            '<div class="stance-column stance-affirmative">'
            "<strong>Affirming exploitation</strong>"
            f"<ul>{affirmative}</ul>"
            "</div>"
            '<div class="stance-column stance-contradicting">'
            "<strong>Not observed / unconfirmed</strong>"
            f"<ul>{contradicting}</ul>"
            "</div>"
            "</div>"
        )
    elif classification == STANCE_CORROBORATED_INDEPENDENT:
        count = stance.independent_source_count
        body = (
            '<p class="stance-summary">'
            f"{count} independent publisher hosts report compatible exploitation "
            "observations with no shared upstream advisory."
            "</p>"
        )
    else:
        if stance.shared_upstream_urls:
            summary = (
                "Cited articles echo a shared upstream advisory rather than "
                "independent observations."
            )
        else:
            summary = "Single-source reporting; independent corroboration not yet established."
        body = f'<p class="stance-summary">{summary}</p>'
    rendered = (
        f'<div class="finding-source-stance" data-stance="{html.escape(classification)}" '
        'role="region" aria-label="Source corroboration and stance">'
        f'<strong class="stance-heading">{html.escape(label)}</strong>'
        f"{body}"
        "</div>"
    )
    _reject_active_content(rendered)
    return rendered


def _finding_reporting_html(
    finding: Finding,
    digest_issue_url: str | None,
    history: str = "",
    *,
    canonical_url: str = PUBLIC_ROOT,
    report_title: str = "SentryInsight Exploitation Report",
    stance: FindingSourceStance | None = None,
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
    stance_html = (
        finding_stance_html(stance, digest_issue_url=digest_issue_url)
        if stance is not None
        else ""
    )
    if not finding.reporting or not digest_issue_url:
        return version_notice + vendor + stance_html + handoff + history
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
        + stance_html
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
    finding_stances: Mapping[str, FindingSourceStance] | None = None,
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
                                stance=(
                                    finding_stances.get(finding.slug)
                                    if finding_stances is not None
                                    else None
                                ),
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
    finding_stances: Mapping[str, FindingSourceStance] | None = None,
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
        finding_stances=finding_stances,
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


def _json_ld_script_payload(payload: Mapping[str, object]) -> str:
    """Serialize JSON-LD safely for embedding inside an HTML5 <script> element."""
    return (
        json.dumps(payload, separators=(",", ":"))
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )


def _template(path: Path, values: dict[str, str]) -> str:
    rendered = path.read_text()
    for key, value in values.items():
        rendered = rendered.replace("{{" + key + "}}", value)
    unresolved = re.findall(r"{{[A-Z0-9_]+}}", rendered)
    if unresolved:
        raise SiteBuildError(f"Unresolved template values: {', '.join(unresolved)}")
    return rewrite_public_urls(rendered)


def _compact_source_coverage(
    coverage: Mapping[str, Any],
) -> dict[str, object]:
    """Return compact inline metadata without embedding the full source plan."""
    counts = coverage.get("counts")
    cited = coverage.get("cited_source_keys")
    compact: dict[str, object] = {
        "schema_version": coverage["schema_version"],
        "coverage_id": coverage["coverage_id"],
        "counts": dict(counts) if isinstance(counts, Mapping) else {},
        "cited_source_keys": (
            list(cited)
            if isinstance(cited, Sequence) and not isinstance(cited, str)
            else []
        ),
    }
    plan = coverage.get("plan")
    if isinstance(plan, Mapping) and "plan_id" in plan:
        compact["plan_id"] = plan["plan_id"]
    return compact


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
    finding_stances: Mapping[str, FindingSourceStance] | None = None,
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
        finding_stances=finding_stances,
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
        metadata["source_coverage"] = _compact_source_coverage(artifact.source_coverage)
    toc = _toc(headings)
    author: dict[str, object] = (
        dict(CANONICAL_AUTHOR_JSON_LD)
        if relative_age
        else {
            "@type": "Person",
            "name": "Michael Rico",
            "url": "https://ricomanifesto.com/",
        }
    )
    identity: dict[str, object] = {
        "@context": "https://schema.org",
        "@type": "WebSite",
        "name": "SentryInsight",
        "url": canonical_url,
        "description": "Current exploitation intelligence for rapid defensive triage.",
        "datePublished": artifact.report_date.isoformat(),
        "dateModified": _timestamp(artifact.generated_at),
        "author": author,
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
                # Hidden text of the usual width: the script's age then moves nothing.
                '<span id="report-age"><span aria-hidden="true" '
                'style="visibility:hidden"> · updated 00h ago</span></span>'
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
            "REPORT_IDENTITY_JSON": _json_ld_script_payload(identity),
        },
    )
