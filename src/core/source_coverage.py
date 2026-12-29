"""Host-owned source coverage, separate from every asserted finding."""

from collections.abc import Mapping, Sequence
from datetime import date
from functools import lru_cache
import html
import json
import re
from typing import TYPE_CHECKING, Any

from markdown_it import MarkdownIt
from .cve import extract_cve_ids
from .heading_identity import normalize_heading_identity
from .report_findings import report_findings
from .report_validation import inline_token_plain_text

from .source_review import (
    SourceReviewError,
    canonical_json,
    digest,
    validate_review_packet,
)

if TYPE_CHECKING:
    from .exploitation_signals import ExploitationSignalsSnapshot
    from .reporting_connections import SourceConnection

COVERAGE_HEADING = "## Source Coverage and Review"


# Parsing a report and rendering its page check the same text one after the other.
# The result depends only on the arguments and is an immutable string, so reuse
# it. Two entries bound the memory to a few megabytes. Errors are never cached.
@lru_cache(maxsize=2)
def visible_candidate_text(report: str, *, reject_host_namespace: bool = False) -> str:
    """Match rendered inline identities without joining unrelated block text.

    The site uses CommonMark and removes raw HTML tokens. Inline text therefore
    stays adjacent through emphasis, links and removed tags, while separate
    blocks retain a boundary. Check both the site's raw heading slug and the
    visible heading identity so encoded/formatted headings cannot impersonate
    its host-owned coverage anchor or label.
    """
    tokens = MarkdownIt("commonmark", {"html": True}).parse(report)
    visible = []
    reserved = normalize_heading_identity(COVERAGE_HEADING)
    for index, token in enumerate(tokens):
        if token.type == "inline":
            visible.append(inline_token_plain_text(token))
        elif token.type in {"code_block", "fence"}:
            visible.append(token.content)
        if reject_host_namespace and token.type == "heading_open":
            inline = tokens[index + 1]
            identities = {
                normalize_heading_identity(inline.content),
                normalize_heading_identity(inline_token_plain_text(inline)),
            }
            if reserved in identities:
                raise SourceReviewError("model_supplied_coverage")
    text = "\n\n".join(visible)
    if reject_host_namespace and re.search(
        r"^\s*(?:source_coverage|source_review_plan|schema_version)\s*:",
        report + "\n" + text,
        re.M | re.I,
    ):
        raise SourceReviewError("model_supplied_coverage")
    return text


def _require(condition: bool) -> None:
    if not condition:
        raise SourceReviewError("invalid_source_coverage")


def _counts(plan: dict[str, Any], cited: Sequence[str]) -> dict[str, int]:
    rows = plan["sources"]
    eligible = sum(row["state"] == "eligible" for row in rows)
    return {
        "input_sources": len(rows),
        "eligible_sources": eligible,
        "cited_sources": len(cited),
        "review_required_sources": sum(
            row["state"] == "review_required" for row in rows
        ),
        "rejected_sources": sum(row["state"] == "source_rejected" for row in rows),
        "unrepresented_eligible_sources": eligible - len(cited),
    }


MAX_DROPPED_FINDINGS = 16
_DROPPED_RULE_PATTERN = re.compile(r"^[a-z0-9_]{1,64}$")
_DROPPED_FIELD_PATTERN = re.compile(r"^[A-Za-z0-9 _-]{1,64}$")

MAX_UNREPRESENTED_ACTIVE_CVES = 16
_UNREPRESENTED_CVE_PATTERN = re.compile(r"^CVE-\d{4}-\d{4,}$")
_UNREPRESENTED_REASON_PATTERN = re.compile(r"^[a-z0-9_]{1,64}$")
_UNREPRESENTED_DISPOSITIONS = frozenset(
    {"blocked_by_source_validation", "eligible_not_cited"}
)
_UNREPRESENTED_TIER_ORDER: tuple[str, ...] = (
    "going_wild",
    "confirmed_exploited",
    "weaponization_watch",
    "observed_in_reporting",
)
_UNREPRESENTED_TIER_PRIORITY: dict[str, int] = {
    tier: index for index, tier in enumerate(_UNREPRESENTED_TIER_ORDER)
}
_UNREPRESENTED_TIER_SHORT_LABELS: dict[str, str] = {
    "going_wild": "Going Wild",
    "confirmed_exploited": "Confirmed Exploited",
    "weaponization_watch": "Weaponization Watch",
    "observed_in_reporting": "Observed in Reporting",
}


def collect_unrepresented_active_cves(
    plan: Mapping[str, Any],
    report_body: str,
    exploitation_signals: "ExploitationSignalsSnapshot | None",
) -> list[dict[str, Any]]:
    """Return active exploited CVEs present in input sources but absent from findings."""
    if exploitation_signals is None:
        return []
    represented_cves: set[str] = set()
    for row in report_findings(report_body).rows:
        represented_cves.update(extract_cve_ids(row.heading))
        represented_cves.update(extract_cve_ids(row.body))
    rows_by_cve: dict[str, list[Mapping[str, Any]]] = {}
    for source_row in plan.get("sources") or ():
        for cve in source_row.get("cves") or ():
            rows_by_cve.setdefault(cve.upper(), []).append(source_row)
    records: list[dict[str, Any]] = []
    for signal in exploitation_signals.signals:
        kev_listed = bool(signal.cisa_kev.listed)
        if signal.tier not in {"going_wild", "confirmed_exploited"} and not kev_listed:
            continue
        cve_id = signal.cve_id.upper()
        if cve_id in represented_cves:
            continue
        matching_rows = rows_by_cve.get(cve_id)
        if not matching_rows:
            continue
        if any(row["state"] == "eligible" for row in matching_rows):
            disposition = "eligible_not_cited"
            reason_codes: list[str] = []
        else:
            disposition = "blocked_by_source_validation"
            reason_codes = sorted(
                {
                    code
                    for row in matching_rows
                    for code in (row.get("reason_codes") or ())
                }
            )
        records.append(
            {
                "cve_id": cve_id,
                "tier": signal.tier,
                "cisa_kev_listed": kev_listed,
                "distinct_publishers_7d": int(
                    signal.reporting_velocity.distinct_publishers_7d
                ),
                "disposition": disposition,
                "reason_codes": reason_codes,
                "source_keys": sorted({row["key"] for row in matching_rows}),
            }
        )
    records.sort(
        key=lambda item: (
            _UNREPRESENTED_TIER_PRIORITY.get(
                item["tier"], len(_UNREPRESENTED_TIER_ORDER)
            ),
            item["cve_id"],
        )
    )
    return records[:MAX_UNREPRESENTED_ACTIVE_CVES]


def _normalize_unrepresented_active_cves(
    entries: Sequence[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not entries:
        return []
    normalized: list[dict[str, Any]] = []
    seen_cves: set[str] = set()
    for entry in entries:
        _require(isinstance(entry, dict))
        _require(
            set(entry)
            == {
                "cve_id",
                "tier",
                "cisa_kev_listed",
                "distinct_publishers_7d",
                "disposition",
                "reason_codes",
                "source_keys",
            }
        )
        cve_id = entry["cve_id"]
        tier = entry["tier"]
        cisa_kev_listed = entry["cisa_kev_listed"]
        distinct_publishers_7d = entry["distinct_publishers_7d"]
        disposition = entry["disposition"]
        reason_codes = entry["reason_codes"]
        source_keys = entry["source_keys"]
        _require(
            isinstance(cve_id, str)
            and bool(_UNREPRESENTED_CVE_PATTERN.fullmatch(cve_id))
            and cve_id not in seen_cves
        )
        seen_cves.add(cve_id)
        _require(isinstance(tier, str) and tier in _UNREPRESENTED_TIER_PRIORITY)
        _require(type(cisa_kev_listed) is bool)
        _require(tier in {"going_wild", "confirmed_exploited"} or cisa_kev_listed)
        _require(
            type(distinct_publishers_7d) is int
            and 0 <= distinct_publishers_7d <= 1_000_000
        )
        _require(
            isinstance(disposition, str) and disposition in _UNREPRESENTED_DISPOSITIONS
        )
        _require(
            isinstance(reason_codes, list)
            and all(
                isinstance(code, str)
                and bool(_UNREPRESENTED_REASON_PATTERN.fullmatch(code))
                for code in reason_codes
            )
        )
        _require(
            isinstance(source_keys, list)
            and bool(source_keys)
            and all(isinstance(key, str) and bool(key) for key in source_keys)
        )
        normalized.append(
            {
                "cve_id": cve_id,
                "tier": tier,
                "cisa_kev_listed": cisa_kev_listed,
                "distinct_publishers_7d": distinct_publishers_7d,
                "disposition": disposition,
                "reason_codes": sorted(set(reason_codes)),
                "source_keys": sorted(set(source_keys)),
            }
        )
    normalized.sort(
        key=lambda item: (
            _UNREPRESENTED_TIER_PRIORITY[item["tier"]],
            item["cve_id"],
        )
    )
    _require(len(normalized) <= MAX_UNREPRESENTED_ACTIVE_CVES)
    return normalized


def _normalize_dropped_findings(
    dropped_findings: Sequence[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not dropped_findings:
        return []
    normalized: list[dict[str, Any]] = []
    for entry in dropped_findings:
        _require(isinstance(entry, dict))
        _require(
            set(entry)
            == {"finding_index", "rule", "field", "repair_attempts", "source_keys"}
        )
        finding_index = entry["finding_index"]
        rule = entry["rule"]
        field = entry["field"]
        repair_attempts = entry["repair_attempts"]
        source_keys = entry["source_keys"]
        _require(type(finding_index) is int and 1 <= finding_index <= 1_000_000)
        _require(isinstance(rule, str) and bool(_DROPPED_RULE_PATTERN.fullmatch(rule)))
        _require(
            field is None
            or (
                isinstance(field, str) and bool(_DROPPED_FIELD_PATTERN.fullmatch(field))
            )
        )
        _require(type(repair_attempts) is int and 0 <= repair_attempts <= 6)
        _require(
            isinstance(source_keys, list)
            and all(isinstance(key, str) and bool(key) for key in source_keys)
        )
        normalized.append(
            {
                "finding_index": finding_index,
                "rule": rule,
                "field": field,
                "repair_attempts": repair_attempts,
                "source_keys": sorted(set(source_keys)),
            }
        )
    _require(len(normalized) <= MAX_DROPPED_FINDINGS)
    return normalized


def make_source_coverage(
    plan: dict[str, Any],
    cited_keys: Sequence[str],
    *,
    dropped_findings: Sequence[dict[str, Any]] | None = None,
    unrepresented_active_cves: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    validate_review_packet(plan)
    cited = sorted(set(cited_keys))
    coverage: dict[str, Any] = {
        "schema_version": 1,
        "plan": plan,
        "cited_source_keys": cited,
        "counts": _counts(plan, cited),
    }
    normalized_dropped = _normalize_dropped_findings(dropped_findings)
    if normalized_dropped:
        coverage["dropped_findings"] = normalized_dropped
    normalized_unrepresented = _normalize_unrepresented_active_cves(
        unrepresented_active_cves
    )
    if normalized_unrepresented:
        coverage["unrepresented_active_cves"] = normalized_unrepresented
    coverage["coverage_id"] = digest(coverage)
    return validate_source_coverage(coverage)


def validate_source_coverage(coverage: Any) -> dict[str, Any]:
    _require(isinstance(coverage, dict))
    base_keys = {"schema_version", "plan", "cited_source_keys", "counts", "coverage_id"}
    optional_keys = {"dropped_findings", "unrepresented_active_cves"}
    _require(base_keys <= set(coverage) <= base_keys | optional_keys)
    _require(
        type(coverage["schema_version"]) is int and coverage["schema_version"] == 1
    )
    plan = validate_review_packet(coverage["plan"])
    cited = coverage["cited_source_keys"]
    _require(
        isinstance(cited, list)
        and bool(cited)
        and all(isinstance(key, str) for key in cited)
    )
    _require(cited == sorted(set(cited)))
    all_keys = {row["key"] for row in plan["sources"]}
    eligible = {row["key"] for row in plan["sources"] if row["state"] == "eligible"}
    _require(set(cited) <= eligible)
    if "dropped_findings" in coverage:
        raw_dropped = coverage["dropped_findings"]
        _require(isinstance(raw_dropped, list) and bool(raw_dropped))
        normalized = _normalize_dropped_findings(raw_dropped)
        _require(raw_dropped == normalized)
        for entry in normalized:
            _require(set(entry["source_keys"]) <= eligible)
    if "unrepresented_active_cves" in coverage:
        raw_unrepresented = coverage["unrepresented_active_cves"]
        _require(isinstance(raw_unrepresented, list) and bool(raw_unrepresented))
        normalized_unrepresented = _normalize_unrepresented_active_cves(
            raw_unrepresented
        )
        _require(raw_unrepresented == normalized_unrepresented)
        for entry in normalized_unrepresented:
            _require(set(entry["source_keys"]) <= all_keys)
    counts = coverage["counts"]
    _require(
        isinstance(counts, dict)
        and all(type(value) is int for value in counts.values())
    )
    _require(counts == _counts(plan, cited))
    _require(
        coverage["coverage_id"]
        == digest({k: v for k, v in coverage.items() if k != "coverage_id"})
    )
    return coverage


def parse_source_coverage(value: str) -> dict[str, Any]:
    try:
        coverage = json.loads(value)
    except (ValueError, RecursionError):
        raise SourceReviewError("invalid_source_coverage") from None
    _require(canonical_json(coverage) == value)
    return validate_source_coverage(coverage)


def _label(value: str) -> str:
    # This text is an article label, not generated report prose or active HTML.
    return re.sub(r"([\\`*_{}\[\]()#+.!|~-])", r"\\\1", html.escape(value))


def source_disposition(row: dict[str, Any], cited: Sequence[str]) -> str:
    if row["state"] == "eligible":
        return (
            "Cited in validated findings"
            if row["key"] in cited
            else "Eligible input; not represented"
        )
    if row["direct_state"] == "eligible":
        return "Held with related source evidence"
    return (
        "Awaiting human review"
        if row["state"] == "review_required"
        else "Rejected by source validation"
    )


def _unrepresented_disposition_short(disposition: str) -> str:
    if disposition == "blocked_by_source_validation":
        return "blocked by source validation"
    return "eligible input not cited"


def _unrepresented_disposition_detail(entry: Mapping[str, Any]) -> str:
    label = _unrepresented_disposition_short(entry["disposition"])
    if entry["disposition"] == "blocked_by_source_validation" and entry["reason_codes"]:
        return f"{label} ({', '.join(entry['reason_codes'])})"
    return label


def _unrepresented_notice_label(entry: Mapping[str, Any]) -> str:
    tags = [_UNREPRESENTED_TIER_SHORT_LABELS[entry["tier"]]]
    if entry["cisa_kev_listed"]:
        tags.append("CISA KEV")
    tags.append(_unrepresented_disposition_short(entry["disposition"]))
    return f"{entry['cve_id']} ({', '.join(tags)})"


def _unrepresented_detail_tags(entry: Mapping[str, Any]) -> str:
    tags = [_UNREPRESENTED_TIER_SHORT_LABELS[entry["tier"]]]
    if entry["cisa_kev_listed"]:
        tags.append("CISA KEV")
    pub_count = entry["distinct_publishers_7d"]
    tags.append(
        "1 publisher in 7d" if pub_count == 1 else f"{pub_count} publishers in 7d"
    )
    return ", ".join(tags)


def coverage_markdown(coverage: dict[str, Any]) -> str:
    validate_source_coverage(coverage)
    counts = coverage["counts"]
    partial = counts["cited_sources"] < counts["input_sources"]
    lines = [
        COVERAGE_HEADING,
        "",
        "**Partial source coverage.**" if partial else "**Source coverage.**",
        (
            f"This report cites {counts['cited_sources']} of {counts['input_sources']} input sources. "
            f"Eligible model inputs: {counts['eligible_sources']}. "
            f"Sources awaiting review: {counts['review_required_sources']}. "
            f"Sources rejected by validation: {counts['rejected_sources']}. "
            f"Eligible sources not represented: {counts['unrepresented_eligible_sources']}."
        ),
        "",
        "These are source counts, not finding counts. Held or rejected sources do not establish findings. "
        "An unrepresented source has not been declared irrelevant or reviewed. "
        "This report covers the eligible evidence, not a complete product advisory.",
    ]
    dropped = coverage.get("dropped_findings") or []
    if dropped:
        summary_items = [
            (
                f"finding #{entry['finding_index']} ({entry['rule']}"
                + (f" on {entry['field']}" if entry["field"] else "")
                + f", {entry['repair_attempts']} repair attempt(s))"
            )
            for entry in dropped
        ]
        lines.extend(
            [
                "",
                (
                    f"**Degraded publication.** {len(dropped)} finding(s) failed validation "
                    f"after bounded repair and were omitted: {'; '.join(summary_items)}. "
                    "Sources cited only by omitted findings remain unrepresented."
                ),
            ]
        )
    unrepresented = coverage.get("unrepresented_active_cves") or []
    if unrepresented:
        rows_by_key = {row["key"]: row for row in coverage["plan"]["sources"]}
        lines.extend(
            [
                "",
                "**Unrepresented active exploitation signals.** "
                "These CVEs carry active exploitation signals in SentryDigest and appeared in "
                "input sources for this run, but are not represented in validated findings:",
                "",
            ]
        )
        for entry in unrepresented:
            detail_tags = _unrepresented_detail_tags(entry)
            disp_text = _unrepresented_disposition_detail(entry)
            source_links = ", ".join(
                f"[{_label(rows_by_key[key]['publisher'] + ' — ' + rows_by_key[key]['title'])}](<{rows_by_key[key]['url']}>)"
                for key in entry["source_keys"]
                if key in rows_by_key
            )
            lines.append(
                f"- **{entry['cve_id']}** ({detail_tags}): {disp_text}. "
                f"Input sources: {source_links}."
            )
    lines.extend(
        [
            "",
            "Linked labels below are article titles, not asserted report findings.",
            "",
            "| Source article | Disposition |",
            "| --- | --- |",
        ]
    )
    for row in coverage["plan"]["sources"]:
        label = _label(row["publisher"] + " — " + row["title"])
        state = source_disposition(row, coverage["cited_source_keys"])
        lines.append(f"| [{label}](<{row['url']}>) | {state} |")
    return "\n".join(lines) + "\n"


def split_source_coverage(body: str, coverage: dict[str, Any]) -> str:
    """Remove only the exact host-owned suffix, never arbitrary coverage prose."""
    suffix = coverage_markdown(coverage).rstrip()
    normalized = body.rstrip()
    _require(normalized.endswith("\n\n" + suffix))
    report = normalized[: -len(suffix)].rstrip()
    visible_candidate_text(report, reject_host_namespace=True)
    return report + "\n"


def coverage_notice_html(coverage: dict[str, Any]) -> str:
    validate_source_coverage(coverage)
    counts = coverage["counts"]
    heading = (
        "Partial source coverage"
        if counts["cited_sources"] < counts["input_sources"]
        else "Source coverage"
    )
    dropped = coverage.get("dropped_findings") or []
    dropped_notice = (
        f" {len(dropped)} finding(s) omitted after repair failure." if dropped else ""
    )
    unrepresented = coverage.get("unrepresented_active_cves") or []
    unrepresented_notice = ""
    if unrepresented:
        items = "; ".join(
            html.escape(_unrepresented_notice_label(entry)) for entry in unrepresented
        )
        unrepresented_notice = (
            f" Active exploitation signal(s) not represented in findings: {items}."
        )
    return (
        '<p id="source-coverage-notice" class="vendor-guidance" role="note">'
        f"<strong>{heading}.</strong> "
        f"{counts['cited_sources']} of {counts['input_sources']} input sources are cited. "
        f"{counts['review_required_sources']} await review; {counts['rejected_sources']} failed source validation."
        f"{dropped_notice}{unrepresented_notice} "
        '<a href="#source-coverage-and-review">Review source dispositions</a>.</p>'
    )


def _short_connection_date(value: date, reference: date | None) -> str:
    label = f"{value.strftime('%b')} {value.day}"
    if reference is not None and value.year == reference.year:
        return label
    return f"{label}, {value.year}"


def _days_apart_label(days: int) -> str:
    return "1 day earlier" if days == 1 else f"{days} days earlier"


def _connection_item_html(
    connection: "SourceConnection",
    *,
    report_href_prefix: str = "reports/",
    reference_date: date | None = None,
) -> str:
    target_date_iso = connection.target_report_date.isoformat()
    href = html.escape(
        f"{report_href_prefix}{target_date_iso}.html#{connection.target_anchor}",
        quote=True,
    )
    date_label = html.escape(
        _short_connection_date(connection.target_report_date, reference_date)
    )
    days_label = html.escape(_days_apart_label(connection.days_apart))
    basis_detail = html.escape(connection.basis_detail_label)
    epistemic_label = html.escape(connection.epistemic_label)
    target_label = html.escape(
        f"{connection.target_publisher} — {connection.target_title}"
    )
    return (
        '<li class="source-connection-item">'
        f'<span class="source-connection-basis" title="{epistemic_label}">'
        f"{basis_detail}</span>"
        '<span aria-hidden="true"> · </span>'
        f'<a href="{href}">{date_label} ({days_label})</a>'
        '<span aria-hidden="true"> — </span>'
        f'<span class="source-connection-target">{target_label}</span>'
        "</li>"
    )


def _related_threads_html(
    coverage: dict[str, Any],
    source_connections: Mapping[str, Sequence["SourceConnection"]],
    *,
    epistemic_disclosure: str | None = None,
    reference_date: date | None = None,
) -> str:
    cited = coverage["cited_source_keys"]
    rows_by_key = {row["key"]: row for row in coverage["plan"]["sources"]}
    thread_items: list[str] = []
    for row in coverage["plan"]["sources"]:
        key = row["key"]
        connections = source_connections.get(key)
        if not connections:
            continue
        source_row = rows_by_key[key]
        source_label = html.escape(
            source_row["publisher"] + " — " + source_row["title"]
        )
        source_url = html.escape(source_row["url"], quote=True)
        disposition = html.escape(source_disposition(source_row, cited))
        links_html = "".join(
            _connection_item_html(conn, reference_date=reference_date)
            for conn in connections
        )
        thread_items.append(
            "<li>"
            f'<p class="source-thread-heading"><a href="{source_url}" '
            f'target="_blank" rel="noopener noreferrer">{source_label}</a> '
            f'<span class="source-connection-meta">({disposition})</span></p>'
            f'<ul class="source-connections-list">{links_html}</ul>'
            "</li>"
        )
    if not thread_items:
        return ""
    disclosure = (
        f'<p class="connections-disclosure">{html.escape(epistemic_disclosure)}</p>'
        if epistemic_disclosure
        else ""
    )
    return (
        '<div id="related-30d-source-threads" class="connections-summary" '
        'role="region" aria-labelledby="related-30d-source-threads-heading">'
        '<p id="related-30d-source-threads-heading" class="connections-summary-heading">'
        "Related 30-day source threads</p>"
        f"{disclosure}"
        f'<ul class="connections-thread-list">{"".join(thread_items)}</ul>'
        "</div>"
    )


def coverage_html(
    coverage: dict[str, Any],
    *,
    source_connections: Mapping[str, Sequence["SourceConnection"]] | None = None,
    epistemic_disclosure: str | None = None,
    reference_date: date | None = None,
) -> str:
    """Controlled markup: all source labels/URLs are escaped, never parsed as HTML."""
    validate_source_coverage(coverage)
    counts = coverage["counts"]
    dropped = coverage.get("dropped_findings") or []
    parts = [
        '<section aria-labelledby="source-coverage-and-review">',
        '<h2 id="source-coverage-and-review">Source Coverage and Review</h2>',
        f"<p>Eligible model inputs: {counts['eligible_sources']}. Eligible sources not represented: "
        f"{counts['unrepresented_eligible_sources']}.</p>",
        "<p>These are source counts, not finding counts. Held or rejected sources do not establish findings. "
        "An unrepresented source has not been declared irrelevant or reviewed. "
        "This report covers the eligible evidence, not a complete product advisory.</p>",
    ]
    if dropped:
        summary_items = [
            html.escape(
                f"finding #{entry['finding_index']} ({entry['rule']}"
                + (f" on {entry['field']}" if entry["field"] else "")
                + f", {entry['repair_attempts']} repair attempt(s))"
            )
            for entry in dropped
        ]
        parts.append(
            f"<p><strong>Degraded publication.</strong> {len(dropped)} finding(s) failed validation "
            f"after bounded repair and were omitted: {'; '.join(summary_items)}. "
            "Sources cited only by omitted findings remain unrepresented.</p>"
        )
    unrepresented = coverage.get("unrepresented_active_cves") or []
    if unrepresented:
        rows_by_key = {row["key"]: row for row in coverage["plan"]["sources"]}
        items_html: list[str] = []
        for entry in unrepresented:
            cve_escaped = html.escape(entry["cve_id"])
            detail_tags = html.escape(_unrepresented_detail_tags(entry))
            disp_text = html.escape(_unrepresented_disposition_detail(entry))
            source_links_html = ", ".join(
                f'<a href="{html.escape(rows_by_key[key]["url"], quote=True)}" '
                'target="_blank" rel="noopener noreferrer">'
                f"{html.escape(rows_by_key[key]['publisher'] + ' — ' + rows_by_key[key]['title'])}</a>"
                for key in entry["source_keys"]
                if key in rows_by_key
            )
            items_html.append(
                "<li>"
                f"<strong>{cve_escaped}</strong> ({detail_tags}): {disp_text}. "
                f"Input sources: {source_links_html}."
                "</li>"
            )
        parts.append(
            '<div id="unrepresented-active-cves" class="unrepresented-active-cves" '
            'role="region" aria-labelledby="unrepresented-active-cves-heading">'
            '<p id="unrepresented-active-cves-heading">'
            "<strong>Unrepresented active exploitation signals.</strong> "
            "These CVEs carry active exploitation signals in SentryDigest and appeared in "
            "input sources for this run, but are not represented in validated findings:</p>"
            f'<ul>{"".join(items_html)}</ul>'
            "</div>"
        )
    if source_connections:
        related_block = _related_threads_html(
            coverage,
            source_connections,
            epistemic_disclosure=epistemic_disclosure,
            reference_date=reference_date,
        )
        if related_block:
            parts.append(related_block)
    parts.append(
        '<table width="100%"><caption>Linked article titles and source dispositions</caption>'
        '<thead><tr><th scope="col">Source article</th><th scope="col">Disposition</th></tr></thead><tbody>',
    )
    for row in coverage["plan"]["sources"]:
        label = html.escape(row["publisher"] + " — " + row["title"])
        url = html.escape(row["url"], quote=True)
        state = source_disposition(row, coverage["cited_source_keys"])
        row_connections = (
            source_connections.get(row["key"]) if source_connections else None
        )
        if row_connections:
            items = "".join(
                _connection_item_html(conn, reference_date=reference_date)
                for conn in row_connections
            )
            state_cell = (
                f"{state}"
                '<div class="source-connections" aria-label="Prior 30-day source connections">'
                f'<ul class="source-connections-list">{items}</ul>'
                "</div>"
            )
        else:
            state_cell = state
        parts.append(
            f'<tr><td><a href="{url}">{label}</a></td><td>{state_cell}</td></tr>'
        )
    parts.append("</tbody></table></section>")
    return "\n".join(parts)
