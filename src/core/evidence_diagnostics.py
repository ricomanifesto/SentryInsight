"""Identify rejected findings and limit diagnostic output to bounded metadata."""

import hashlib
from typing import Any, Mapping

from .cve import extract_cve_ids
from .report_findings import FindingRow
from .reporting import ReportingGroundingError, ReportingSource

DETAIL_FIELDS = (
    "Affected Versions",
    "Exceptions",
    "Recommended Actions",
    "Vendor Links",
)


class EvidenceError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "finding_evidence_rejected",
        field: str | None = None,
        expected: str | int | bool | None = None,
        observed: str | int | bool | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.field = field
        self.expected = expected
        self.observed = observed
        self.finding_index: int | None = None
        self.cves: tuple[str, ...] = ()
        self.source_keys: tuple[str, ...] = ()
        self.finding_sha256: str | None = None
        # Set only when a finding's heading and CVE IDs field disagree.
        self.heading_cves: tuple[str, ...] = ()
        self.field_cves: tuple[str, ...] = ()
        self.cve_field_shape: str | None = None


def _identify(
    error: EvidenceError, row: FindingRow, catalog: Mapping[str, ReportingSource]
) -> None:
    """Attach the rejected finding's bounded identity: index, scope and digest."""
    error.finding_index = row.index
    error.cves = row.cves
    error.source_keys = tuple(key for key in row.cited_keys if key in catalog)
    error.finding_sha256 = row.sha256


def _safe_diagnostic_value(value: str | int | bool | None) -> str | int | bool | None:
    """Only categorical states, booleans and bounded counts may reach logs."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if 0 <= value <= 1_000_000 else "invalid"
    return (
        value
        if value
        in {
            "active",
            "observed",
            "potential",
            "not_observed",
            "unknown",
            "missing",
            "invalid",
        }
        else "invalid"
    )


def _logged_cves(cves: tuple[str, ...]) -> list[str]:
    return [cve for cve in cves if len(cve) <= 64][:32]


def grounding_failure_diagnostic(
    report: str,
    catalog: Mapping[str, ReportingSource],
    error: EvidenceError | ReportingGroundingError,
) -> dict[str, Any]:
    """Bounded metadata for logs; never include source, candidate, URL or error text."""
    evidence_error = error if isinstance(error, EvidenceError) else None
    cves = evidence_error.cves if evidence_error else ()
    logged_cves = _logged_cves(cves)
    selected = evidence_error.source_keys if evidence_error else ()
    relevant = [catalog[key] for key in dict.fromkeys(selected) if key in catalog]
    relevant.extend(
        source
        for key, source in catalog.items()
        if key not in selected
        and (not cves or set(cves) & set(extract_cve_ids(source.content)))
    )
    return {
        "schema_version": 1,
        "stage": (
            "finding_evidence"
            if evidence_error and evidence_error.code != "finding_cve_identity_mismatch"
            else "reporting_identity"
        ),
        "code": (
            evidence_error.code if evidence_error else "reporting_identity_rejected"
        ),
        "field": (
            evidence_error.field
            if evidence_error
            and evidence_error.field
            in {
                *DETAIL_FIELDS,
                "Exploitation Status",
                "Reporting",
                "CVE IDs",
                "Action",
                "prose",
                "summary",
            }
            else None
        ),
        "expected": (
            _safe_diagnostic_value(evidence_error.expected) if evidence_error else None
        ),
        "observed": (
            _safe_diagnostic_value(evidence_error.observed) if evidence_error else None
        ),
        "finding_index": evidence_error.finding_index if evidence_error else None,
        "finding_sha256": evidence_error.finding_sha256 if evidence_error else None,
        "cves": logged_cves,
        "cves_truncated": len(cves) - len(logged_cves),
        **(
            {
                "heading_cves": _logged_cves(evidence_error.heading_cves),
                "field_cves": _logged_cves(evidence_error.field_cves),
                "cve_field_shape": evidence_error.cve_field_shape,
            }
            if evidence_error and evidence_error.cve_field_shape
            else {}
        ),
        "report_sha256": hashlib.sha256(report.encode()).hexdigest(),
        "sources": [
            {
                "key": source.key,
                "content_kind": (
                    source.content_kind
                    if source.content_kind in {"feed", "article"}
                    else "unknown"
                ),
                "content_chars": len(source.content),
                "content_sha256": hashlib.sha256(source.content.encode()).hexdigest(),
            }
            for source in relevant[:32]
        ],
        "sources_truncated": max(0, len(relevant) - 32),
    }
