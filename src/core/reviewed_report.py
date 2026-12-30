"""Strict whole-candidate validation after source review, before coverage rendering."""

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

from .article_policy import contains_virtual_event_tag
from .article_prompt import format_article_summary
from .cve import CVE_ID_PATTERN, extract_cve_ids
from .derivations import derivation_scope
from .exploitation_coverage import collect_exploitation_relevant_prompt_cves
from .exploitation_signals import (
    ExploitationSignalsSnapshot,
    coerce_exploitation_signals,
)
from .finding_evidence import (
    UNICODE_DASH_RE,
    EvidenceError,
    disambiguate_duplicate_finding_slugs,
    sanitize_empty_finding_fields,
    sanitize_finding_artifact_fields,
    sanitize_vendor_links,
    validate_finding_evidence,
    validate_vendor_links,
)
from .finding_grouping import group_related_findings
from .report_artifact import DIGEST_ARCHIVE_ROOT, parse_report_artifact
from .reporting import (
    REPORTING_KEY_PATTERN,
    ReportingGroundingError,
    ReportingSource,
    deserialize_reporting_catalog,
    resolve_reporting_keys,
    serialize_reporting_catalog,
)
from .report_findings import FIELD, report_findings
from .report_severity import (
    critical_first,
    has_critical_claim_without_known_severity,
    restore_source_severity,
)
from .report_validation import (
    ReportValidationIssue,
    blocking_issues,
    inspect_required_section_headings,
    prepare_generated_report,
    validate_report_content,
)
from .source_coverage import (
    collect_unrepresented_active_cves,
    coverage_markdown,
    make_source_coverage,
    visible_candidate_text,
)
from .source_review import (
    ADVISORY_POLICY_VERSIONS,
    PLAN_KEY,
    SourceReviewError,
    SourceReviewPlan,
    canonical_json,
    plan_reporting_catalog,
    review_articles,
    validate_review_packet,
)
from .version_references import resolve_analysis_version_references


class ReviewedReportValidationError(ValueError):
    def __init__(self, issues: list[ReportValidationIssue]):
        self.issues = issues
        super().__init__("Report validation failed")


@dataclass(frozen=True)
class ReviewedReport:
    report: str
    coverage: dict[str, Any]
    catalog: dict[str, ReportingSource]
    source: str
    grounded_report: str
    # Bounded advisory grounding and non-blocking severity observations.
    advisories: tuple[dict, ...] = ()

    @property
    def covered_report(self) -> str:
        return self.report.rstrip() + "\n\n" + coverage_markdown(self.coverage)


def analysis_review_plan(
    result: Mapping[str, Any], *, advisory: bool = False
) -> SourceReviewPlan:
    """Host metadata is mandatory; there is no legacy live-generation fallback."""
    if PLAN_KEY not in result or "reporting_metadata_cves" not in result:
        raise SourceReviewError("source_review_plan_missing")
    supplied = validate_review_packet(result[PLAN_KEY])
    metadata = result["reporting_metadata_cves"]
    if not isinstance(metadata, dict):
        raise SourceReviewError("invalid_source_metadata")
    try:
        catalog = deserialize_reporting_catalog(result.get("reporting_sources", []))
    except (ReportingGroundingError, TypeError, KeyError):
        raise SourceReviewError("invalid_review_input_catalog") from None
    # An advisory resolver accepts strict (v1) and advisory (v2, v3, v4) plans;
    # a strict resolver never accepts an advisory plan.
    planned_policy = supplied["policy_version"]
    planned_advisory = planned_policy in ADVISORY_POLICY_VERSIONS
    if planned_advisory and not advisory:
        raise SourceReviewError("source_review_plan_mismatch")
    plan = plan_reporting_catalog(
        catalog,
        metadata,
        advisory=planned_advisory,
        policy_version=planned_policy,
    )
    if plan.packet != supplied:
        raise SourceReviewError("source_review_plan_mismatch")
    return plan


class ReportingSelectionError(SourceReviewError):
    """A categorical identity rejection with no source or candidate text."""

    def __init__(self, code: str, finding_index: int):
        super().__init__(code)
        self.finding_index = finding_index


def _prepare_reporting_selection(
    report: str, plan: SourceReviewPlan
) -> tuple[str, list[str]]:
    """Canonicalize exact code-wrapped identities, then enforce admission.

    Never infer an identity from URLs, labels, substrings or nearby evidence.
    Every downstream validator receives the same canonical Reporting fields.
    """
    table = report_findings(report)
    if not table.has_section:
        raise SourceReviewError("review_candidate_missing_findings")
    cited: set[str] = set()
    eligible = set(plan.eligible_keys)

    def prepare(row):
        body = row.body
        fields = row.reporting_fields

        def reject(code):
            raise ReportingSelectionError(code, row.index)

        if len(fields) != 1:
            reject("invalid_reporting_field_count")
        field = fields[0]
        keys = []
        for token in field["value"].split(","):
            key = token.strip()
            if key.startswith("`") and key.endswith("`"):
                key = key[1:-1]
            if not REPORTING_KEY_PATTERN.fullmatch(key):
                reject("invalid_reporting_source_syntax")
            if key not in plan.catalog:
                reject("unknown_reporting_source")
            if key not in eligible:
                reject("quarantined_reporting_source")
            if key in keys:
                reject("duplicate_reporting_source")
            keys.append(key)
        cited.update(keys)
        return (
            row.heading
            + body[: field.start("value")]
            + ", ".join(keys)
            + body[field.end("value") :]
        )

    # A list, not a generator: a callback's exception propagates unchanged.
    canonical = table.render([(row.start, row.end, prepare(row)) for row in table.rows])
    if not cited:
        raise SourceReviewError("review_candidate_missing_findings")
    return canonical, sorted(cited)


def resolve_reviewed_analysis(
    result: Mapping[str, Any],
    *,
    on_stage: Callable[[str], None] | None = None,
    advisory: bool = False,
    dropped_findings: Sequence[dict[str, Any]] = (),
    exploitation_signals: ExploitationSignalsSnapshot | Mapping[str, Any] | None = None,
) -> ReviewedReport:
    """Validate every finding; optionally observe fixed stage names, never text.

    ``advisory`` keeps site-safety, structure and source-identity checks
    blocking, but records accuracy rejections (unresolvable versions,
    ungrounded finding evidence, out-of-scope CVEs, report-quality issues) as
    bounded reasons in ``advisories`` and publishes the report.
    """
    with derivation_scope():
        return _resolve_reviewed_analysis(
            result,
            on_stage=on_stage,
            advisory=advisory,
            dropped_findings=dropped_findings,
            exploitation_signals=exploitation_signals,
        )


# The rest of a field's line, then any lines before a blank line or a new field.
_FIELD_REMAINDER = re.compile(r".*(?:\n(?!-\s+\*\*|\s*$).*)*", re.MULTILINE)


def _cve_field_shape(body: str) -> str:
    """Name how a rejected CVE IDs field is written, for logs only.

    Reads the same matches as the check, so the name fits the logged field IDs.
    """
    fields = [match for match in FIELD.finditer(body) if match[1] == "CVE IDs"]
    if len(fields) != 1:
        return "repeated" if fields else "missing"
    [field] = fields
    value = field[2]
    # The field grammar skips line breaks, so a value can start on a later line.
    starts_below = "\n" in body[field.end(1) : field.start(2)]
    remainder = _FIELD_REMAINDER.match(body, field.end(2))
    below = remainder[0] if remainder else ""
    if len(extract_cve_ids(UNICODE_DASH_RE.sub("-", value + below))) > len(
        extract_cve_ids(value + below)
    ):
        return "unusual_hyphen"
    if extract_cve_ids(below) or (starts_below and extract_cve_ids(value)):
        return "ids_on_following_lines"
    if starts_below or not value:
        return "empty"
    if not extract_cve_ids(value):
        return "text_without_ids"
    extra = CVE_ID_PATTERN.sub("", value).strip(" ,\t")
    return "ids_with_other_text" if extra else "ids_only"


def _validate_finding_identities(report: str) -> None:
    """Fresh identity must agree before any stage unions CVEs for scoping.

    A descriptive heading may name a subset of a joint finding's explicit IDs.
    Historical artifact parsing intentionally keeps its existing grammar.
    """
    for row in report_findings(report).rows:
        fields = [value for name, value in row.pairs if name == "CVE IDs"]
        heading_cves = set(extract_cve_ids(row.heading)) | set(
            extract_cve_ids(visible_candidate_text(row.heading))
        )
        explicit_cves = set(extract_cve_ids(fields[0])) if len(fields) == 1 else set()
        if len(fields) > 1 or not heading_cves <= explicit_cves:
            error = EvidenceError(
                "Finding heading and explicit CVE identity disagree",
                code="finding_cve_identity_mismatch",
                field="CVE IDs",
                expected=True,
                observed=False,
            )
            error.finding_index = row.index
            error.cves = row.cves
            error.source_keys = row.cited_keys
            error.finding_sha256 = row.sha256
            error.heading_cves = tuple(sorted(heading_cves))
            error.field_cves = tuple(
                dict.fromkeys(cve for value in fields for cve in extract_cve_ids(value))
            )
            error.cve_field_shape = _cve_field_shape(row.body)
            raise error


def _resolve_reviewed_analysis(
    result: Mapping[str, Any],
    *,
    on_stage: Callable[[str], None] | None,
    advisory: bool,
    dropped_findings: Sequence[dict[str, Any]] = (),
    exploitation_signals: ExploitationSignalsSnapshot | Mapping[str, Any] | None = None,
) -> ReviewedReport:
    from .validation_diagnostics import severity_advisory, validation_diagnostic

    advisories: list[dict] = []
    current = {"stage": "candidate_structure"}

    def stage(name: str) -> None:
        current["stage"] = name
        if on_stage is not None:
            on_stage(name)

    def advise(error: Exception) -> None:
        advisories.append(validation_diagnostic(current["stage"], error))

    stage("candidate_structure")
    raw = result.get("exploitation_report")
    if not isinstance(raw, str):
        raise SourceReviewError("invalid_review_candidate")
    if contains_virtual_event_tag(raw):
        raise ReviewedReportValidationError(
            [
                ReportValidationIssue(
                    "virtual_event_promotion",
                    "Report contains a blocked [Virtual Event] promotion.",
                )
            ]
        )
    visible_candidate_text(raw, reject_host_namespace=True)
    section_counts, _ = inspect_required_section_headings(raw)
    duplicates = [
        ReportValidationIssue(
            "duplicate_section", f"Report repeats required section: {section}"
        )
        for section, count in section_counts.items()
        if count > 1
    ]
    if duplicates:
        # Reject the whole response before a first-section parser can rewrite
        # only part of it. Never choose, truncate or merge competing drafts.
        raise ReviewedReportValidationError(duplicates)
    stage("source_review")
    plan = analysis_review_plan(result, advisory=advisory)
    if not plan.eligible_keys:
        raise SourceReviewError("source_review_required")
    stage("reporting_identity")
    prepared, cited = _prepare_reporting_selection(prepare_generated_report(raw), plan)
    _validate_finding_identities(prepared)
    eligible_cves = {
        cve
        for row in plan.packet["sources"]
        if row["state"] == "eligible"
        for cve in row["cves"]
    }
    candidate_cves = set(extract_cve_ids(prepared)) | set(
        extract_cve_ids(visible_candidate_text(prepared))
    )
    if not candidate_cves <= eligible_cves:
        if not advisory:
            raise SourceReviewError("out_of_scope_candidate_cve")
        advise(SourceReviewError("out_of_scope_candidate_cve"))
    catalog = plan.eligible_catalog
    stage("version_references")
    canonical = resolve_analysis_version_references(
        {
            **result,
            "exploitation_report": prepared,
            "reporting_sources": serialize_reporting_catalog(catalog),
        },
        on_reject=advise if advisory else None,
    )
    stage("finding_evidence")
    if advisory:
        # Normalize contract fields and neutralize invalid or unsupported vendor
        # links and empty detail fields before grouping so combining citations
        # never legitimizes an unsupported link and omitted/malformed fields use
        # conservative absence/unknown markers instead of failing artifact parsing.
        canonical = sanitize_finding_artifact_fields(canonical, catalog, on_drop=advise)
        canonical = sanitize_vendor_links(canonical, catalog, on_drop=advise)
        canonical = sanitize_empty_finding_fields(canonical, catalog, on_drop=advise)
    grouped = group_related_findings(canonical, catalog)
    if grouped != canonical:
        # Combining citations must never legitimize a link that its original
        # finding did not support. Recheck the combined evidence below too.
        validate_vendor_links(canonical, catalog)
        canonical = grouped
    if advisory:
        canonical = disambiguate_duplicate_finding_slugs(
            canonical, catalog, on_drop=advise
        )
        # Source identity stays blocking even when grounding is advisory.
        validate_vendor_links(canonical, catalog)
    resolved_signals = coerce_exploitation_signals(
        exploitation_signals
        if exploitation_signals is not None
        else result.get("exploitation_signals")
    )
    try:
        if resolved_signals is not None:
            validate_finding_evidence(
                canonical, catalog, exploitation_signals=resolved_signals
            )
        else:
            validate_finding_evidence(canonical, catalog)
    except EvidenceError as exc:
        if not advisory:
            raise
        advise(exc)
    canonical, restored_severity = restore_source_severity(canonical, catalog)
    if restored_severity:
        advisories.append(
            severity_advisory("severity_recovered_from_sources", restored_severity)
        )
    if has_critical_claim_without_known_severity(canonical):
        advisories.append(
            severity_advisory("all_severity_unknown_with_critical_claim", 0)
        )
    stage("reporting_identity")
    resolved = resolve_reporting_keys(canonical, catalog)
    stage("report_content")
    # Use the prompt's pure inventory; never trust result-supplied expected IDs.
    expected_cves = {
        cve
        for article in review_articles(plan)
        for cve in collect_exploitation_relevant_prompt_cves(
            format_article_summary(article)
        )
    }
    issues = validate_report_content(
        resolved, expected_cves=expected_cves, require_descriptive_titles=True
    )
    if advisory:
        blocking = blocking_issues(issues)
        if len(blocking) < len(issues):
            advise(
                ReviewedReportValidationError(
                    [issue for issue in issues if issue not in blocking]
                )
            )
        issues = blocking
    if issues:
        raise ReviewedReportValidationError(issues)
    stage("source_coverage")
    unrepresented_active = collect_unrepresented_active_cves(
        plan.packet, resolved, resolved_signals
    )
    coverage = make_source_coverage(
        plan.packet,
        cited,
        dropped_findings=dropped_findings,
        unrepresented_active_cves=unrepresented_active,
    )
    stage("report_artifact")
    report_date = str(
        result.get("date") or datetime.now(timezone.utc).date().isoformat()
    )
    generated_at = str(
        result.get("generated_at")
        or datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
    front_matter = (
        "---\nschema_version: 5\n"
        f"report_date: {report_date}\ngenerated_at: {generated_at}\n"
        f"digest_issue_url: {DIGEST_ARCHIVE_ROOT}{report_date}/\n"
        f"source_coverage: {canonical_json(coverage)}\n---\n"
    )
    footer = "\n\n" + coverage_markdown(coverage)

    # Keep finding positions stable until artifact validation succeeds. A
    # reordered draft would direct bounded repairs at the wrong raw finding.
    parse_report_artifact(front_matter + resolved.strip() + footer)
    going_wild = (
        resolved_signals.going_wild_cves if resolved_signals is not None else ()
    )
    resolved = critical_first(resolved, going_wild_cves=going_wild)
    canonical = critical_first(canonical, going_wild_cves=going_wild)
    source = front_matter + resolved.strip() + footer
    return ReviewedReport(
        resolved, coverage, catalog, source, canonical, tuple(advisories)
    )
