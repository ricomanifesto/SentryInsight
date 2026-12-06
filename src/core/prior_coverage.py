"""Deterministic, zero-network prior-archive lookup for CVE editorial context.

Scans dated ``YYYY-MM-DD.md`` archive files strictly earlier than a cutoff date
and extracts bounded metadata only for complete CVE IDs present in the current
run's eligible source catalog. Never returns raw prose or version strings.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timezone
import logging
from pathlib import Path
import re
from typing import Any

from .cve import extract_cve_ids
from .report_artifact import (
    CVE_ID_PATTERN,
    Finding,
    ReportArtifactError,
    parse_report_artifact,
)
from .source_review import SourceReviewPlan

logger = logging.getLogger(__name__)

DEFAULT_MAX_REPORTS = 30
DATED_REPORT_PATTERN = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")


def _parse_before_date(value: str | date | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        return date.fromisoformat(cleaned)
    raise ValueError("before_date must be a YYYY-MM-DD date string or date")


def resolve_prior_coverage_reports_dir(
    config: Mapping[str, Any] | None,
) -> Path | None:
    """Resolve the dated archive directory from config, or ``None`` if unset.

    Returns ``None`` when neither an explicit ``reports_dir`` nor an
    ``output_path`` is configured (keeping synthetic calls and frozen benchmarks
    stateless), or when prior coverage is explicitly disabled.
    """
    if not isinstance(config, Mapping):
        return None
    analysis = config.get("analysis")
    analysis_map = analysis if isinstance(analysis, Mapping) else {}
    if analysis_map.get("prior_coverage") is False:
        return None
    for container in (config, analysis_map):
        if "reports_dir" in container:
            raw = container["reports_dir"]
            if isinstance(raw, (str, Path)) and str(raw).strip():
                return Path(raw)
            return None
    output_path = config.get("output_path")
    if isinstance(output_path, (str, Path)) and str(output_path).strip():
        return Path(output_path).parent / "reports"
    return None


def resolve_prior_coverage_before_date(
    config: Mapping[str, Any] | None,
) -> str:
    """Resolve the exclusive ``YYYY-MM-DD`` upper bound for archive lookup."""
    if isinstance(config, Mapping):
        analysis = config.get("analysis")
        analysis_map = analysis if isinstance(analysis, Mapping) else {}
        for container in (config, analysis_map):
            if "before_date" in container and container["before_date"] is not None:
                parsed = _parse_before_date(container["before_date"])
                if parsed is None:
                    raise ValueError("before_date must be a non-empty YYYY-MM-DD date")
                return parsed.isoformat()
    return datetime.now(timezone.utc).date().isoformat()


def _eligible_complete_cves(plan: SourceReviewPlan) -> set[str]:
    eligible_catalog = plan.eligible_catalog
    if not eligible_catalog:
        return set()
    cves: set[str] = set()
    for row in plan.packet.get("sources", ()):
        if row.get("key") not in eligible_catalog:
            continue
        for cve in row.get("cves", ()):
            if isinstance(cve, str) and CVE_ID_PATTERN.fullmatch(cve.strip()):
                cves.add(cve.strip().upper())
    for source in eligible_catalog.values():
        for field in (
            source.content,
            source.title,
            source.publisher,
            source.url,
            *source.links,
        ):
            for cve in extract_cve_ids(field):
                if CVE_ID_PATTERN.fullmatch(cve):
                    cves.add(cve.upper())
    return cves


def collect_prior_coverage(
    plan: SourceReviewPlan,
    reports_dir: Path | None = None,
    *,
    before_date: str | date | None = None,
    max_reports: int = DEFAULT_MAX_REPORTS,
) -> list[dict[str, object]]:
    """Collect bounded prior-archive CVE coverage for ``plan.eligible_catalog``.

    Scans up to the ``max_reports`` most recent dated ``YYYY-MM-DD.md`` files in
    ``reports_dir`` strictly earlier than ``before_date`` (when provided),
    skipping symlinks, corrupt/unparseable files, and date-mismatched files.
    """
    cutoff = _parse_before_date(before_date)
    if reports_dir is None or max_reports <= 0:
        return []
    eligible_cves = _eligible_complete_cves(plan)
    if not eligible_cves:
        return []
    if reports_dir.is_symlink() or not reports_dir.is_dir():
        return []

    candidates: list[tuple[date, Path]] = []
    try:
        entries = list(reports_dir.iterdir())
    except OSError as exc:
        logger.warning(
            "Unable to scan prior archive directory (%s)", type(exc).__name__
        )
        return []

    for path in entries:
        match = DATED_REPORT_PATTERN.fullmatch(path.name)
        if not match or path.is_symlink() or not path.is_file():
            continue
        try:
            file_date = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if cutoff is not None and file_date >= cutoff:
            continue
        candidates.append((file_date, path))

    if not candidates:
        return []

    candidates.sort(key=lambda item: (item[0], item[1].name))
    bounded = candidates[-max_reports:]

    counts: dict[str, int] = {}
    latest: dict[str, tuple[date, Finding]] = {}

    for file_date, path in bounded:
        try:
            source = path.read_text(encoding="utf-8")
            artifact = parse_report_artifact(source)
        except (OSError, UnicodeDecodeError, ReportArtifactError, ValueError) as exc:
            logger.warning(
                "Skipping unparseable archived report %s (%s)",
                path.name,
                type(exc).__name__,
            )
            continue
        if artifact.report_date != file_date or (
            cutoff is not None and artifact.report_date >= cutoff
        ):
            logger.warning(
                "Skipping date-mismatched archived report %s",
                path.name,
            )
            continue

        seen_in_report: set[str] = set()
        for finding in artifact.findings:
            for cve in finding.cve_ids:
                normalized = cve.upper()
                if normalized not in eligible_cves or normalized in seen_in_report:
                    continue
                seen_in_report.add(normalized)
                counts[normalized] = counts.get(normalized, 0) + 1
                latest[normalized] = (artifact.report_date, finding)

    return [
        {
            "cve_id": cve_id,
            "report_dates_count": counts[cve_id],
            "latest_report_date": latest_date.isoformat(),
            "latest_exploitation_status": latest_finding.exploitation_status.value,
            "previously_cited_reporting_keys": sorted(
                {ref.digest_fragment for ref in latest_finding.reporting}
            ),
        }
        for cve_id, (latest_date, latest_finding) in sorted(latest.items())
    ]
