"""Normalize generated fields and check vendor links against cited sources."""

import re
from typing import Any, Mapping

from .cve import extract_cve_ids
from .evidence_diagnostics import EvidenceError, _identify
from .heading_identity import normalize_heading_identity
from .report_findings import report_findings
from .report_validation import has_meaningful_list_suffix, indentation_columns
from .reporting import ReportingGroundingError, ReportingSource, normalize_reporting_url
from .version_state import ABSENT

VENDOR_LINKS_FIELD = re.compile(
    r"^(?P<prefix>-[ \t]+\*\*Vendor Links(?:\*\*:|:\*\*)[ \t]*)(?P<value>[^\r\n]*)$",
    re.MULTILINE,
)
EMPTY_DETAIL_FIELD = re.compile(
    r"^(?P<prefix>-[ \t]+\*\*(?P<name>Exceptions|Recommended Actions)(?:\*\*:|:\*\*)[ \t]*)(?P<value>[^\r\n]*)$",
    re.MULTILINE,
)
CVE_IDS_FIELD_LINE = re.compile(
    r"^(?P<prefix>-[ \t]+\*\*CVE IDs?(?:\*\*:|:\*\*)[ \t]*)(?P<value>[^\r\n]*)(?:\r?\n|$)",
    re.MULTILINE,
)
ARTIFACT_FIELD_LINE = re.compile(
    r"^(?P<prefix>-[ \t]+\*\*(?P<name>Severity|Exploitation Status|Action|Exceptions|Recommended Actions|Vendor Links)(?:\*\*:|:\*\*)[ \t]*)(?P<value>[^\r\n]*)(?P<eol>\r?\n|$)",
    re.MULTILINE,
)
PARTIAL_CVE_RE = re.compile(r"\bCVE-\d{4}-\d{0,3}(?!\d)", re.IGNORECASE)
COMPLETE_CVE_RE = re.compile(r"^CVE-\d{4}-\d{4,}$", re.IGNORECASE)
UNICODE_DASH_RE = re.compile("[\u2010\u2011\u2012\u2013\u2014\u2212]")
CVE_PLACEHOLDERS = frozenset(
    {
        "none",
        "n/a",
        "na",
        "none assigned",
        "not assigned",
        "unassigned",
        "not applicable",
        "none stated",
        "not stated",
        "not stated in supplied sources",
        "pending",
        "tbd",
        "unknown",
        "not available",
        "no cve",
        "no cves",
        "no cve assigned",
    }
)
TRIAGE_ENUMS: dict[str, tuple[frozenset[str], str]] = {
    "Severity": (
        frozenset({"critical", "high", "medium", "low", "unknown"}),
        "unknown",
    ),
    "Exploitation Status": (
        frozenset({"active", "observed", "potential", "not_observed", "unknown"}),
        "unknown",
    ),
    "Action": (
        frozenset({"patch", "mitigate", "investigate", "monitor", "none"}),
        "none",
    ),
}
SEVERITY_WITH_NOTE_RE = re.compile(
    r"^(critical|high|medium|low|unknown)(?:\s*\([^)]*\)|\s*[-—–]\s*cvss\b.*)?$",
    re.IGNORECASE,
)


def _clean_inline_enum(value: str) -> str:
    cleaned = value.strip().rstrip(".,;").strip()
    while len(cleaned) >= 2 and (
        (cleaned.startswith("`") and cleaned.endswith("`"))
        or (cleaned.startswith("**") and cleaned.endswith("**"))
        or (cleaned.startswith("*") and cleaned.endswith("*"))
    ):
        if cleaned.startswith("**") and cleaned.endswith("**"):
            cleaned = cleaned[2:-2].strip()
        else:
            cleaned = cleaned[1:-1].strip()
        cleaned = cleaned.rstrip(".,;").strip()
    return cleaned


def _normalize_triage_value(name: str, raw: str) -> tuple[str, bool]:
    """Normalize unambiguous formatting slips; fall back conservatively if invalid."""
    allowed, fallback = TRIAGE_ENUMS[name]
    stripped = raw.strip()
    if stripped.casefold() in allowed:
        return stripped.casefold(), False
    cleaned = _clean_inline_enum(stripped).casefold()
    if name == "Exploitation Status" and cleaned in {"not observed", "not-observed"}:
        return "not_observed", True
    if cleaned in allowed:
        return cleaned, True
    if name == "Severity":
        note_match = SEVERITY_WITH_NOTE_RE.fullmatch(cleaned)
        if note_match:
            return note_match.group(1).casefold(), True
    return fallback, True


def _finding_slug(title: str) -> str:
    slug = normalize_heading_identity(title)
    if COMPLETE_CVE_RE.fullmatch(slug):
        return f"finding-{slug}"
    return slug


def _append_finding_lines(body: str, extra_lines: list[str]) -> str:
    if not extra_lines:
        return body
    stripped = body.rstrip("\r\n")
    trailing = body[len(stripped) :]
    prefix = "\n" if stripped else ""
    return stripped + prefix + "\n".join(extra_lines) + (trailing or "\n")


def sanitize_finding_artifact_fields(
    report: str,
    catalog: Mapping[str, ReportingSource],
    *,
    on_drop: Any = None,
) -> str:
    """Advisory-only deterministic normalization for finding contract fields.

    Runs before vendor-link sanitization and grouping so duplicate fields,
    omitted required fields, triage formatting slips, and placeholder/formatted
    CVE IDs cannot crash report artifact parsing. Never invents higher
    severity, exploitation claims, or CVE identifiers.
    """
    table = report_findings(report)
    if not table.has_section:
        return report
    replacements: list[tuple[int, int, str]] = []
    for row in table.rows:
        body = row.body
        changed = False

        def emit(
            code: str,
            message: str,
            field: str,
            *,
            expected: str | int | bool | None = True,
            observed: str | int | bool | None = False,
        ) -> None:
            if on_drop is None:
                return
            error = EvidenceError(
                message,
                code=code,
                field=field,
                expected=expected,
                observed=observed,
            )
            _identify(error, row, catalog)
            on_drop(error)

        # 1. Collapse duplicate detail/triage fields and normalize triage values.
        grouped_matches: dict[str, list[re.Match[str]]] = {}
        for match in ARTIFACT_FIELD_LINE.finditer(body):
            grouped_matches.setdefault(match["name"], []).append(match)

        body_edits: list[tuple[int, int, str]] = []
        for name, matches in grouped_matches.items():
            if name in {"Exceptions", "Recommended Actions", "Vendor Links"}:
                if len(matches) > 1:
                    changed = True
                    emit(
                        "duplicate_finding_field",
                        f"Duplicate {name} field",
                        name,
                    )
                    values: list[str] = []
                    for match in matches:
                        val = match["value"].strip()
                        if val and val != ABSENT and val not in values:
                            values.append(val)
                    merged = "; ".join(values) if values else ABSENT
                    eol = matches[0]["eol"]
                    body_edits.append(
                        (
                            matches[0].start(),
                            matches[0].end(),
                            f"- **{name}**: {merged}{eol}",
                        )
                    )
                    for extra in matches[1:]:
                        body_edits.append((extra.start(), extra.end(), ""))
                continue

            # Triage fields: Severity, Exploitation Status, Action.
            normalized_values = [
                _normalize_triage_value(name, match["value"]) for match in matches
            ]
            if len(matches) > 1:
                changed = True
                emit("duplicate_finding_field", f"Duplicate {name} field", name)
                distinct = list(dict.fromkeys(val for val, _ in normalized_values))
                chosen = distinct[0] if len(distinct) == 1 else TRIAGE_ENUMS[name][1]
                eol = matches[0]["eol"]
                body_edits.append(
                    (
                        matches[0].start(),
                        matches[0].end(),
                        f"- **{name}**: {chosen}{eol}",
                    )
                )
                for extra in matches[1:]:
                    body_edits.append((extra.start(), extra.end(), ""))
            else:
                chosen, altered = normalized_values[0]
                if altered:
                    changed = True
                    code = (
                        "unsupported_exploitation_status"
                        if name == "Exploitation Status"
                        else "detail_not_grounded"
                    )
                    emit(code, f"Normalized invalid {name} value", name)
                    eol = matches[0]["eol"]
                    body_edits.append(
                        (
                            matches[0].start(),
                            matches[0].end(),
                            f"- **{name}**: {chosen}{eol}",
                        )
                    )

        # 2. Normalize CVE IDs to the complete identifiers it names, or drop a line
        # that names none. A partial identifier may be a truncated real CVE, so
        # its line is left for artifact parsing to reject. Commentary is never
        # kept, and no identifier is added that the finding did not already state.
        cve_matches = list(CVE_IDS_FIELD_LINE.finditer(body))
        if len(cve_matches) == 1 and not PARTIAL_CVE_RE.search(
            UNICODE_DASH_RE.sub("-", cve_matches[0]["value"])
        ):
            cve_match = cve_matches[0]
            raw_cve = cve_match["value"].strip()
            eol = "\n" if cve_match.group(0).endswith("\n") else ""
            dashed = UNICODE_DASH_RE.sub("-", raw_cve)
            named = extract_cve_ids(dashed)
            stated = [cve for cve in named if COMPLETE_CVE_RE.fullmatch(cve)]
            if raw_cve and stated and len(stated) == len(named):
                canonical_cves = ", ".join(stated)
                if canonical_cves != raw_cve:
                    changed = True
                    emit(
                        "detail_not_grounded",
                        "Normalized CVE IDs formatting",
                        "CVE IDs",
                    )
                    body_edits.append(
                        (
                            cve_match.start(),
                            cve_match.end(),
                            f"- **CVE IDs**: {canonical_cves}{eol}",
                        )
                    )
            elif raw_cve and not named:
                changed = True
                cleaned_placeholder = _clean_inline_enum(raw_cve).casefold()
                emit(
                    "missing_detail_field",
                    (
                        "Dropped placeholder CVE IDs"
                        if cleaned_placeholder in CVE_PLACEHOLDERS
                        else "Dropped CVE IDs without a complete identifier"
                    ),
                    "CVE IDs",
                )
                body_edits.append((cve_match.start(), cve_match.end(), ""))

        if body_edits:
            for start, end, text in sorted(body_edits, reverse=True):
                body = body[:start] + text + body[end:]

        # 3. Insert omitted required triage or detail fields with conservative defaults.
        present = {match["name"] for match in ARTIFACT_FIELD_LINE.finditer(body)}
        missing_lines: list[str] = []
        for name, (_, default_value) in TRIAGE_ENUMS.items():
            if name not in present:
                changed = True
                emit("missing_detail_field", f"Missing {name}", name)
                missing_lines.append(f"- **{name}**: {default_value}")
        for name in ("Exceptions", "Recommended Actions", "Vendor Links"):
            if name not in present:
                changed = True
                emit("missing_detail_field", f"Missing {name}", name)
                missing_lines.append(f"- **{name}**: {ABSENT}")
        if missing_lines:
            body = _append_finding_lines(body, missing_lines)

        if changed:
            replacements.append((row.body_start, row.end, body))

    return table.render(replacements) if replacements else report


def disambiguate_duplicate_finding_slugs(
    report: str,
    catalog: Mapping[str, ReportingSource],
    *,
    on_drop: Any = None,
) -> str:
    """Advisory-only disambiguation for distinct findings that produce the same slug."""
    table = report_findings(report)
    if not table.has_section:
        return report
    seen: set[str] = set()
    replacements: list[tuple[int, int, str]] = []
    for row in table.rows:
        slug = _finding_slug(row.title)
        if not slug:
            continue
        if slug not in seen:
            seen.add(slug)
            continue
        suffix = 2
        candidate_title = f"{row.title} ({suffix})"
        candidate_slug = _finding_slug(candidate_title)
        while candidate_slug in seen:
            suffix += 1
            candidate_title = f"{row.title} ({suffix})"
            candidate_slug = _finding_slug(candidate_title)
        seen.add(candidate_slug)
        if on_drop is not None:
            error = EvidenceError(
                "Disambiguated duplicate finding heading",
                code="duplicate_finding_field",
                expected=True,
                observed=False,
            )
            _identify(error, row, catalog)
            on_drop(error)
        eol = "\n" if row.heading.endswith("\n") else ""
        replacements.append((row.start, row.body_start, f"### {candidate_title}{eol}"))
    return table.render(replacements) if replacements else report


def _has_indented_follower(body: str, line_end: int) -> bool:
    for line in body[line_end:].splitlines():
        if not line.strip():
            continue
        return indentation_columns(line) > 0
    return False


def sanitize_empty_finding_fields(
    report: str,
    catalog: Mapping[str, ReportingSource],
    *,
    on_drop: Any = None,
) -> str:
    """Advisory fallback for empty or punctuation-only finding detail/CVE fields.

    Replaces empty or punctuation-only Exceptions and Recommended Actions values
    with the explicit absence marker without inventing content, and omits an
    empty CVE IDs line on a finding that names no CVEs.
    """
    table = report_findings(report)
    replacements: list[tuple[int, int, str]] = []
    for row in table.rows:
        for match in EMPTY_DETAIL_FIELD.finditer(row.body):
            value = match["value"].strip()
            if has_meaningful_list_suffix(value) or _has_indented_follower(
                row.body, match.end()
            ):
                continue
            name = match["name"]
            error = EvidenceError(
                f"Missing {name}",
                code="missing_detail_field",
                field=name,
                expected=True,
                observed=False,
            )
            _identify(error, row, catalog)
            if on_drop is not None:
                on_drop(error)
            replacements.append(
                (
                    row.body_start + match.start(),
                    row.body_start + match.end(),
                    f"- **{name}**: {ABSENT}",
                )
            )
        if not row.cves:
            for match in CVE_IDS_FIELD_LINE.finditer(row.body):
                value = match["value"].strip()
                if has_meaningful_list_suffix(value) or _has_indented_follower(
                    row.body, match.end()
                ):
                    continue
                replacements.append(
                    (
                        row.body_start + match.start(),
                        row.body_start + match.end(),
                        "",
                    )
                )
    return table.render(sorted(replacements)) if replacements else report


def sanitize_vendor_links(
    report: str,
    catalog: Mapping[str, ReportingSource],
    *,
    on_drop: Any = None,
) -> str:
    """Drop invalid or unsupported vendor links from findings without dropping the finding.

    Valid, source-supported vendor links on the same finding are preserved. If no
    supported links remain, the field is replaced with the explicit absence marker.
    """
    table = report_findings(report)
    replacements: list[tuple[int, int, str]] = []
    for row in table.rows:
        keys = row.cited_keys
        links = {link for key in keys if key in catalog for link in catalog[key].links}
        for match in VENDOR_LINKS_FIELD.finditer(row.body):
            value = match["value"].strip()
            if value == ABSENT:
                continue
            if not value:
                if _has_indented_follower(row.body, match.end()):
                    continue
                error = EvidenceError(
                    "Missing Vendor Links",
                    code="missing_detail_field",
                    field="Vendor Links",
                    expected=True,
                    observed=False,
                )
                _identify(error, row, catalog)
                if on_drop is not None:
                    on_drop(error)
                replacements.append(
                    (
                        row.body_start + match.start(),
                        row.body_start + match.end(),
                        f"- **Vendor Links**: {ABSENT}",
                    )
                )
                continue
            entries = [entry.strip() for entry in value.split(";")]
            kept: list[str] = []
            changed = False
            for entry in entries:
                if not entry:
                    changed = True
                    error = EvidenceError(
                        "Unsupported vendor link",
                        code="invalid_vendor_link",
                        field="Vendor Links",
                        expected=True,
                        observed=False,
                    )
                    _identify(error, row, catalog)
                    if on_drop is not None:
                        on_drop(error)
                    continue
                try:
                    normalized = normalize_reporting_url(entry)
                except ReportingGroundingError:
                    changed = True
                    error = EvidenceError(
                        "Unsupported vendor link",
                        code="invalid_vendor_link",
                        field="Vendor Links",
                        expected=True,
                        observed=False,
                    )
                    _identify(error, row, catalog)
                    if on_drop is not None:
                        on_drop(error)
                    continue
                if normalized not in links:
                    changed = True
                    error = EvidenceError(
                        "Unsupported vendor link",
                        code="unsupported_vendor_link",
                        field="Vendor Links",
                        expected=True,
                        observed=False,
                    )
                    _identify(error, row, catalog)
                    if on_drop is not None:
                        on_drop(error)
                    continue
                if normalized not in kept:
                    kept.append(normalized)
            if changed:
                replacement = "; ".join(kept) if kept else ABSENT
                replacements.append(
                    (
                        row.body_start + match.start(),
                        row.body_start + match.end(),
                        f"- **Vendor Links**: {replacement}",
                    )
                )
    return table.render(replacements) if replacements else report


def validate_vendor_links(report: str, catalog: Mapping[str, ReportingSource]) -> None:
    """Every vendor link must be a supplied link of the finding's cited sources.

    This is source identity, not grounding, so advisory grounding still runs
    it for every finding. Strict validation applies the same rule in place.
    """
    for row in report_findings(report).rows:
        fields = row.fields()
        value = fields.get("Vendor Links", "").strip()
        if not value or value == ABSENT:
            continue
        keys = row.cited_keys
        links = {link for key in keys if key in catalog for link in catalog[key].links}
        code = None
        try:
            normalized = [
                normalize_reporting_url(entry.strip()) for entry in value.split(";")
            ]
        except ReportingGroundingError:
            code = "invalid_vendor_link"
        else:
            if any(entry not in links for entry in normalized):
                code = "unsupported_vendor_link"
        if code is not None:
            error = EvidenceError(
                "Unsupported vendor link",
                code=code,
                field="Vendor Links",
                expected=True,
                observed=False,
            )
            _identify(error, row, catalog)
            raise error
