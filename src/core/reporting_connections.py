"""Deterministic 30-day cross-report source connections per reporting-connections-v1."""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .report_artifact import Finding, ReportArtifact
from .reporting import (
    ReportingGroundingError,
    normalize_reporting_url,
    reporting_fragment,
    reporting_key,
)
from .source_review import BULK_QUARANTINE_REASONS

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONTRACT_PATH = REPO_ROOT / "contracts" / "reporting-connections-v1.json"

CVE_PATTERN = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*")
POSSESSIVE_PATTERN = re.compile(r"['’]s\b")
VERSION_NUMBER_PATTERN = re.compile(r"^\d+(?:\.\d+)*$")
IPV4_PATTERN = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
NON_IDENTIFIER_ALNUM_PATTERN = re.compile(
    r"^(?:\d+(?:st|nd|rd|th|k|m|b|gb|mb|kb|tb|x|d|h|hr|hrs|min|sec)"
    r"|\d+-(?:day|hour|month|year|bit|char|command|week)s?"
    r"|\d{4}q[1-4])$",
    re.IGNORECASE,
)

AD_UTM_MEDIA = frozenset({"display", "paid_media", "paid_display", "paid"})
SPONSOR_DIVIDER_UTM_MEDIA = frozenset({"paid_media", "paid_display"})
STANDARD_DOMAIN_OR_FILE_SUFFIXES = frozenset(
    {
        "ai",
        "apk",
        "app",
        "aspx",
        "biz",
        "cfm",
        "cn",
        "co",
        "com",
        "css",
        "csv",
        "de",
        "dev",
        "dll",
        "dmg",
        "edu",
        "exe",
        "fr",
        "gif",
        "gov",
        "gz",
        "htm",
        "html",
        "info",
        "io",
        "iso",
        "jp",
        "jpeg",
        "jpg",
        "js",
        "json",
        "jsp",
        "md",
        "msi",
        "net",
        "online",
        "org",
        "pdf",
        "php",
        "png",
        "ps1",
        "py",
        "ru",
        "sh",
        "site",
        "svg",
        "tar",
        "top",
        "txt",
        "uk",
        "us",
        "xml",
        "xyz",
        "yaml",
        "yml",
        "zip",
    }
)
SINGULAR_SKIP_SUFFIXES = (
    "ss",
    "us",
    "is",
    "os",
    "as",
    "js",
    "ts",
    "cs",
    "ws",
    "ps",
    "ms",
)
ES_PLURAL_SUFFIXES = ("ches", "shes", "xes", "zes", "sses")
MAX_SHARED_CVE_LABEL_TERMS = 16


@dataclass(frozen=True)
class ConnectionsContract:
    """Loaded parameters and vocabularies from reporting-connections-v1."""

    window_days: int
    min_days_apart: int
    exclude_same_source_url: bool
    max_connections_per_item: int
    max_anchor_doc_count: int
    max_anchor_doc_ratio: float
    min_corpus_size_for_ratio: int
    min_corroborating_terms_for_single_title_anchor: int
    min_distinctive_anchors_without_title_both: int
    basis_priority: tuple[str, ...]
    epistemic_labels: Mapping[str, str]
    epistemic_disclosure: str
    stopwords: frozenset[str]
    generic_security_terms: frozenset[str]


@lru_cache(maxsize=4)
def load_connections_contract(
    contract_path: Path = DEFAULT_CONTRACT_PATH,
) -> ConnectionsContract:
    """Load and cache the reporting-connections-v1 contract."""
    data = json.loads(contract_path.read_text(encoding="utf-8"))
    params = data["parameters"]
    norm = data["normalization_and_tokenization"]
    return ConnectionsContract(
        window_days=int(params["window_days"]),
        min_days_apart=int(params["min_days_apart"]),
        exclude_same_source_url=bool(params["exclude_same_source_url"]),
        max_connections_per_item=int(params["max_connections_per_item"]),
        max_anchor_doc_count=int(params["max_anchor_doc_count"]),
        max_anchor_doc_ratio=float(params["max_anchor_doc_ratio"]),
        min_corpus_size_for_ratio=int(params["min_corpus_size_for_ratio"]),
        min_corroborating_terms_for_single_title_anchor=int(
            params["min_corroborating_terms_for_single_title_anchor"]
        ),
        min_distinctive_anchors_without_title_both=int(
            params["min_distinctive_anchors_without_title_both"]
        ),
        basis_priority=tuple(str(item) for item in params["basis_priority"]),
        epistemic_labels=dict(params["epistemic_labels"]),
        epistemic_disclosure=str(params["epistemic_disclosure"]),
        stopwords=frozenset(str(word).lower() for word in norm["stopwords"]),
        generic_security_terms=frozenset(
            str(word).lower() for word in norm["generic_security_terms"]
        ),
    )


def _utm_media(url: str) -> set[str]:
    try:
        query = parse_qs(urlsplit(url).query)
    except ValueError:
        return set()
    return {value.strip().lower() for value in query.get("utm_medium", ())}


def _hostname(url: str) -> str | None:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    return host.lower() if host else None


def extract_editorial_links(source_url: str, links: Sequence[str]) -> tuple[str, ...]:
    """Normalize editorial outbound links while filtering ad and widget URLs."""
    try:
        normalized_source = normalize_reporting_url(source_url)
    except ReportingGroundingError:
        normalized_source = ""
    source_host = _hostname(normalized_source) if normalized_source else None

    raw_links = [
        str(link).strip() for link in links if isinstance(link, str) and link.strip()
    ]
    cutoff = len(raw_links)
    if source_host is not None:
        sponsor_indices = [
            index
            for index, link in enumerate(raw_links)
            if _utm_media(link) & SPONSOR_DIVIDER_UTM_MEDIA
        ]
        if sponsor_indices:
            last_sponsor = sponsor_indices[-1]
            tail = raw_links[last_sponsor + 1 :]
            if tail and all(_hostname(item) == source_host for item in tail):
                cutoff = last_sponsor

    cleaned: list[str] = []
    seen: set[str] = set()
    for link in raw_links[:cutoff]:
        if _utm_media(link) & AD_UTM_MEDIA:
            continue
        try:
            normalized = normalize_reporting_url(link)
        except ReportingGroundingError:
            continue
        if normalized == normalized_source or normalized in seen:
            continue
        seen.add(normalized)
        cleaned.append(normalized)
    return tuple(cleaned)


def _singularize(word: str) -> str:
    lower = word.lower()
    if len(lower) > 4 and lower.endswith("ies"):
        return lower[:-3] + "y"
    if len(lower) > 4 and lower.endswith(ES_PLURAL_SUFFIXES):
        return lower[:-2]
    if (
        len(lower) > 3
        and lower.endswith("s")
        and not lower.endswith(SINGULAR_SKIP_SUFFIXES)
    ):
        return lower[:-1]
    return lower


def _is_global_ipv4(token: str) -> bool:
    if not IPV4_PATTERN.fullmatch(token):
        return False
    try:
        return ipaddress.IPv4Address(token).is_global
    except ValueError:
        return False


def _is_dotted_brand(token: str) -> bool:
    if "." not in token or _is_global_ipv4(token):
        return False
    if VERSION_NUMBER_PATTERN.fullmatch(token):
        return False
    parts = token.split(".")
    if len(parts) < 2 or any(not part for part in parts):
        return False
    if not any(ch.isalpha() for ch in token):
        return False
    if parts[-1].lower() in STANDARD_DOMAIN_OR_FILE_SUFFIXES:
        return False
    return True


def _is_camel_case(token: str) -> bool:
    has_lower = any("a" <= ch <= "z" for ch in token)
    has_inner_upper = any("A" <= ch <= "Z" for ch in token[1:])
    return has_lower and has_inner_upper


def _is_all_caps(token: str) -> bool:
    letters = [ch for ch in token if ch.isalpha()]
    return len(letters) >= 3 and all("A" <= ch <= "Z" for ch in letters)


def _is_alnum_identifier(token: str) -> bool:
    if len(token) < 3 or NON_IDENTIFIER_ALNUM_PATTERN.fullmatch(token):
        return False
    has_letter = any(ch.isalpha() for ch in token)
    has_digit = any(ch.isdigit() for ch in token)
    return has_letter and has_digit


def _has_structural_signature(token: str) -> bool:
    if _is_global_ipv4(token):
        return True
    if VERSION_NUMBER_PATTERN.fullmatch(token) or not any(ch.isalpha() for ch in token):
        return False
    if "." in token:
        return _is_dotted_brand(token)
    return _is_camel_case(token) or _is_all_caps(token) or _is_alnum_identifier(token)


def _is_capitalized_proper_noun(token: str) -> bool:
    if len(token) < 4 or "." in token:
        return False
    return (
        "A" <= token[0] <= "Z"
        and all("a" <= ch <= "z" for ch in token[1:] if ch.isalpha())
        and any("a" <= ch <= "z" for ch in token[1:])
    )


def _is_sentence_case_title(title: str) -> bool:
    cleaned = POSSESSIVE_PATTERN.sub("", title)
    tokens = [
        match.group(0)
        for match in TOKEN_PATTERN.finditer(cleaned)
        if any(ch.isalpha() for ch in match.group(0))
    ]
    later_long = [tok for tok in tokens[1:] if len(tok) >= 4]
    if len(later_long) < 2:
        return False
    capitalized = sum(1 for tok in later_long if "A" <= tok[0] <= "Z")
    return capitalized < (len(later_long) / 2)


def _is_sentence_initial(text: str, start: int) -> bool:
    prefix = text[:start].rstrip()
    if not prefix:
        return True
    trimmed = prefix.rstrip("\"'“‘([{")
    if not trimmed:
        return True
    return trimmed[-1] in ".!?\n"


def _anchor_key(token: str) -> str:
    lower = token.lower()
    if _is_dotted_brand(token):
        return lower.replace(".", "")
    return lower


def _is_excluded_anchor(token: str, key: str, contract: ConnectionsContract) -> bool:
    lower = token.lower()
    if CVE_PATTERN.fullmatch(token):
        return True
    if VERSION_NUMBER_PATTERN.fullmatch(token) and not _is_global_ipv4(token):
        return True
    if "." in token and not _is_global_ipv4(token) and not _is_dotted_brand(token):
        return True
    if len(token) < 3:
        return True
    excluded = contract.stopwords | contract.generic_security_terms
    singular = _singularize(lower)
    return lower in excluded or key in excluded or singular in excluded


def _display_priority(surface: str) -> tuple[int, int, str]:
    """Prefer dotted brand forms (GL.iNet), then CamelCase, then ALL-CAPS."""
    if _is_dotted_brand(surface):
        rank = 0
    elif _is_camel_case(surface):
        rank = 1
    elif _is_all_caps(surface):
        rank = 2
    else:
        rank = 3
    return (rank, -len(surface), surface)


def _pick_preferred_display(existing: str | None, candidate: str) -> str:
    if existing is None:
        return candidate
    return min(existing, candidate, key=_display_priority)


def _extract_anchors(
    title: str,
    summary: str,
    contract: ConnectionsContract,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return ``(title_anchors, all_anchors)`` mapping canonical key -> display."""
    cleaned_title = POSSESSIVE_PATTERN.sub("", title)
    cleaned_summary = POSSESSIVE_PATTERN.sub("", summary)
    sentence_case = _is_sentence_case_title(title)

    summary_capitalized: set[str] = set()
    summary_anchors: dict[str, str] = {}
    for match in TOKEN_PATTERN.finditer(cleaned_summary):
        token = match.group(0)
        if "A" <= token[0] <= "Z":
            summary_capitalized.add(token.lower())
        key = _anchor_key(token)
        if _is_excluded_anchor(token, key, contract):
            continue
        if _has_structural_signature(token) or (
            _is_capitalized_proper_noun(token)
            and not _is_sentence_initial(cleaned_summary, match.start())
        ):
            summary_anchors[key] = _pick_preferred_display(
                summary_anchors.get(key), token
            )

    title_anchors: dict[str, str] = {}
    for match in TOKEN_PATTERN.finditer(cleaned_title):
        token = match.group(0)
        key = _anchor_key(token)
        if _is_excluded_anchor(token, key, contract):
            continue
        accepted = _has_structural_signature(token) or (
            _is_capitalized_proper_noun(token)
            and (sentence_case or token.lower() in summary_capitalized)
        )
        if accepted:
            title_anchors[key] = _pick_preferred_display(title_anchors.get(key), token)

    all_anchors = dict(summary_anchors)
    for key, surface in title_anchors.items():
        all_anchors[key] = _pick_preferred_display(all_anchors.get(key), surface)
    return title_anchors, all_anchors


def _extract_corroborating_terms(
    title: str,
    summary: str,
    contract: ConnectionsContract,
) -> frozenset[str]:
    """Extract normalized non-stopword terms used for single-anchor corroboration."""
    terms: set[str] = set()
    for text in (title, summary):
        cleaned = POSSESSIVE_PATTERN.sub("", text)
        for match in TOKEN_PATTERN.finditer(cleaned):
            raw = match.group(0)
            if CVE_PATTERN.fullmatch(raw):
                continue
            pieces = [raw]
            if "-" in raw or "_" in raw:
                pieces.extend(part for part in re.split(r"[-_]+", raw) if part)
            for piece in pieces:
                lower = piece.lower()
                if VERSION_NUMBER_PATTERN.fullmatch(lower):
                    continue
                if sum(1 for ch in lower if "a" <= ch <= "z") < 3:
                    continue
                singular = _singularize(lower)
                if lower in contract.stopwords or singular in contract.stopwords:
                    continue
                terms.add(singular)
    return frozenset(terms)


@dataclass(frozen=True)
class ConnectionItem:
    """Normalized source item participating in 30-day connection evaluation."""

    source_key: str
    reporting_fragment: str
    url: str
    issue_date: date
    effective_date: date
    title: str
    publisher: str
    summary: str
    cves: frozenset[str]
    editorial_links: tuple[str, ...]
    title_anchors: Mapping[str, str]
    all_anchors: Mapping[str, str]
    corroborating_terms: frozenset[str]
    cited_finding_slugs: tuple[str, ...] = ()
    cited_finding_cves: Mapping[str, tuple[str, ...]] | None = None

    @classmethod
    def from_fields(
        cls,
        *,
        url: str,
        issue_date: date,
        title: str,
        publisher: str,
        summary: str = "",
        published_at: datetime | None = None,
        cves: Sequence[str] = (),
        links: Sequence[str] = (),
        source_key: str | None = None,
        cited_finding_slugs: Sequence[str] = (),
        cited_finding_cves: Mapping[str, tuple[str, ...]] | None = None,
        contract: ConnectionsContract | None = None,
    ) -> ConnectionItem:
        active_contract = contract or load_connections_contract()
        normalized_url = normalize_reporting_url(url)
        resolved_key = source_key or reporting_key(normalized_url)
        fragment = f"#{reporting_fragment(normalized_url)}"
        effective = (
            published_at.astimezone(timezone.utc).date()
            if published_at is not None
            else issue_date
        )

        extracted_cves: set[str] = set()
        for value in cves:
            if isinstance(value, str):
                for match in CVE_PATTERN.findall(value):
                    extracted_cves.add(match.upper())
        for text in (title, summary):
            for match in CVE_PATTERN.findall(text):
                extracted_cves.add(match.upper())

        editorial = extract_editorial_links(normalized_url, links)
        title_anchors, all_anchors = _extract_anchors(title, summary, active_contract)
        corroborating = _extract_corroborating_terms(title, summary, active_contract)
        return cls(
            source_key=resolved_key,
            reporting_fragment=fragment,
            url=normalized_url,
            issue_date=issue_date,
            effective_date=effective,
            title=title,
            publisher=publisher,
            summary=summary,
            cves=frozenset(extracted_cves),
            editorial_links=editorial,
            title_anchors=title_anchors,
            all_anchors=all_anchors,
            corroborating_terms=corroborating,
            cited_finding_slugs=tuple(cited_finding_slugs),
            cited_finding_cves=cited_finding_cves,
        )


@dataclass(frozen=True)
class SourceConnection:
    """One verified 30-day cross-report connection from a current source to a prior source."""

    source_key: str
    source_url: str
    source_title: str
    source_publisher: str
    target_key: str
    target_url: str
    target_title: str
    target_publisher: str
    target_report_date: date
    target_anchor: str
    target_cited_in_finding: bool
    basis: str
    epistemic_label: str
    days_apart: int
    shared_terms: tuple[str, ...]
    corroborating_terms: tuple[str, ...]

    @property
    def basis_detail_label(self) -> str:
        """Human-readable epistemic basis phrase for rendered HTML."""
        if self.basis == "cites_prior_source":
            return "cites earlier report source"
        if self.basis == "same_cve":
            if len(self.shared_terms) > MAX_SHARED_CVE_LABEL_TERMS:
                shown = ", ".join(self.shared_terms[:MAX_SHARED_CVE_LABEL_TERMS])
                remaining = len(self.shared_terms) - MAX_SHARED_CVE_LABEL_TERMS
                return f"shared CVE ({shown}, +{remaining} more)"
            return f"shared CVE ({', '.join(self.shared_terms)})"
        return f"related 30-day thread · shared terms: {', '.join(self.shared_terms)}"


@dataclass(frozen=True)
class ConnectionEvaluation:
    """Result of evaluating a single source-target candidate pair."""

    connected: bool
    reason: str | None = None
    connection: SourceConnection | None = None


@dataclass(frozen=True)
class ReportConnections:
    """All bounded 30-day connections projected for one current report."""

    report_date: date
    window_days: int
    archive_dates_scanned: tuple[date, ...]
    prior_items_scanned: int
    epistemic_disclosure: str
    connections_by_source: Mapping[str, tuple[SourceConnection, ...]]

    @property
    def all_connections(self) -> tuple[SourceConnection, ...]:
        items: list[SourceConnection] = []
        for group in self.connections_by_source.values():
            items.extend(group)
        return tuple(items)


def _target_anchor_for(
    target: ConnectionItem, *, basis: str, shared_terms: tuple[str, ...]
) -> tuple[str, bool]:
    if not target.cited_finding_slugs:
        return "source-coverage-and-review", False
    if basis == "same_cve":
        if target.cited_finding_cves:
            shared_set = set(shared_terms)
            for slug in target.cited_finding_slugs:
                if shared_set & set(target.cited_finding_cves.get(slug, ())):
                    return slug, True
        return "source-coverage-and-review", False
    return target.cited_finding_slugs[0], True


def evaluate_connection(
    source: ConnectionItem,
    target: ConnectionItem,
    *,
    corpus_size: int = 0,
    anchor_doc_counts: Mapping[str, int] | None = None,
    contract: ConnectionsContract | None = None,
) -> ConnectionEvaluation:
    """Evaluate whether ``source`` connects backward within 30 days to ``target``."""
    active_contract = contract or load_connections_contract()

    if active_contract.exclude_same_source_url and source.url == target.url:
        return ConnectionEvaluation(connected=False, reason="same_source")

    days_apart = (source.effective_date - target.effective_date).days
    if (
        source.issue_date <= target.issue_date
        or days_apart < active_contract.min_days_apart
    ):
        return ConnectionEvaluation(connected=False, reason="not_strictly_earlier")
    if days_apart > active_contract.window_days:
        return ConnectionEvaluation(connected=False, reason="outside_30d_window")

    def _build_match(
        basis: str,
        shared_terms: tuple[str, ...],
        corroborating_terms: tuple[str, ...] = (),
    ) -> ConnectionEvaluation:
        anchor, cited = _target_anchor_for(
            target, basis=basis, shared_terms=shared_terms
        )
        return ConnectionEvaluation(
            connected=True,
            connection=SourceConnection(
                source_key=source.source_key,
                source_url=source.url,
                source_title=source.title,
                source_publisher=source.publisher,
                target_key=target.source_key,
                target_url=target.url,
                target_title=target.title,
                target_publisher=target.publisher,
                target_report_date=target.issue_date,
                target_anchor=anchor,
                target_cited_in_finding=cited,
                basis=basis,
                epistemic_label=active_contract.epistemic_labels[basis],
                days_apart=days_apart,
                shared_terms=shared_terms,
                corroborating_terms=corroborating_terms,
            ),
        )

    for basis in active_contract.basis_priority:
        if basis == "same_cve":
            shared_cves = tuple(sorted(source.cves & target.cves))
            if shared_cves:
                return _build_match("same_cve", shared_cves)
        elif basis == "cites_prior_source":
            if target.url in source.editorial_links:
                return _build_match("cites_prior_source", (target.url,))
        elif basis == "inferred_30d_thread":
            raw_shared = sorted(set(source.all_anchors) & set(target.all_anchors))
            if not raw_shared:
                return ConnectionEvaluation(
                    connected=False, reason="no_distinctive_anchor"
                )

            bounded_shared: list[str] = []
            for key in raw_shared:
                doc_count = (
                    int(anchor_doc_counts.get(key, 0))
                    if anchor_doc_counts is not None
                    else 0
                )
                if doc_count > active_contract.max_anchor_doc_count:
                    continue
                if (
                    corpus_size >= active_contract.min_corpus_size_for_ratio
                    and corpus_size > 0
                    and (doc_count / corpus_size) > active_contract.max_anchor_doc_ratio
                ):
                    continue
                bounded_shared.append(key)

            if not bounded_shared:
                return ConnectionEvaluation(
                    connected=False, reason="anchor_exceeds_frequency_bound"
                )

            title_both = [
                key
                for key in bounded_shared
                if key in source.title_anchors and key in target.title_anchors
            ]
            either_title = [
                key
                for key in bounded_shared
                if key in source.title_anchors or key in target.title_anchors
            ]
            excluded_anchor_forms: set[str] = set(bounded_shared)
            for key in bounded_shared:
                excluded_anchor_forms.add(_singularize(key))
                for surface in (
                    source.all_anchors.get(key),
                    target.all_anchors.get(key),
                ):
                    if surface:
                        lower_surface = surface.lower()
                        excluded_anchor_forms.add(lower_surface)
                        excluded_anchor_forms.add(_singularize(lower_surface))
            corroborating = tuple(
                sorted(
                    (source.corroborating_terms & target.corroborating_terms)
                    - excluded_anchor_forms
                )
            )
            enough_multi_anchor = (
                len(bounded_shared)
                >= active_contract.min_distinctive_anchors_without_title_both
                and len(either_title) >= 1
            )
            enough_single_title_anchor = (
                len(title_both) >= 1
                and len(corroborating)
                >= active_contract.min_corroborating_terms_for_single_title_anchor
            )
            if enough_multi_anchor or enough_single_title_anchor:
                shared_display = tuple(
                    _pick_preferred_display(
                        source.all_anchors.get(key),
                        target.all_anchors[key],
                    )
                    for key in bounded_shared
                )
                return _build_match(
                    "inferred_30d_thread", shared_display, corroborating
                )
            return ConnectionEvaluation(
                connected=False, reason="insufficient_corroboration"
            )

    return ConnectionEvaluation(connected=False, reason="no_distinctive_anchor")


def _finding_citations_by_source(
    findings: Sequence[Finding],
) -> tuple[dict[str, list[str]], dict[str, tuple[str, ...]]]:
    slugs_by_source: dict[str, list[str]] = {}
    cves_by_slug: dict[str, tuple[str, ...]] = {}
    for finding in findings:
        cves_by_slug[finding.slug] = finding.cve_ids
        for ref in finding.reporting:
            key = reporting_key(ref.url)
            entries = slugs_by_source.setdefault(key, [])
            if finding.slug not in entries:
                entries.append(finding.slug)
    return slugs_by_source, cves_by_slug


def _items_from_artifact(
    artifact: ReportArtifact, contract: ConnectionsContract
) -> list[ConnectionItem]:
    if artifact.schema_version != 5 or not isinstance(artifact.source_coverage, dict):
        return []
    plan = artifact.source_coverage.get("plan")
    if not isinstance(plan, dict):
        return []
    sources = plan.get("sources")
    if not isinstance(sources, list):
        return []
    slugs_by_source, cves_by_slug = _finding_citations_by_source(artifact.findings)
    items: list[ConnectionItem] = []
    for row in sources:
        if not isinstance(row, dict):
            continue
        url = row.get("url")
        title = row.get("title")
        publisher = row.get("publisher")
        if not (
            isinstance(url, str)
            and isinstance(title, str)
            and isinstance(publisher, str)
        ):
            continue
        key = row.get("key")
        source_key = key if isinstance(key, str) and key else None
        raw_reasons = row.get("reason_codes")
        is_bulk_quarantined = isinstance(raw_reasons, (list, tuple)) and bool(
            {reason for reason in raw_reasons if isinstance(reason, str)}
            & BULK_QUARANTINE_REASONS
        )
        if is_bulk_quarantined:
            raw_cves = (
                row.get("metadata_cves")
                if isinstance(row.get("metadata_cves"), list)
                else ()
            )
        else:
            raw_cves = row.get("cves") if isinstance(row.get("cves"), list) else ()
        raw_links = row.get("links") if isinstance(row.get("links"), list) else ()
        try:
            resolved_key = source_key or reporting_key(url)
            item = ConnectionItem.from_fields(
                url=url,
                issue_date=artifact.report_date,
                title=title,
                publisher=publisher,
                cves=raw_cves,
                links=raw_links,
                source_key=resolved_key,
                cited_finding_slugs=slugs_by_source.get(resolved_key, ()),
                cited_finding_cves=cves_by_slug,
                contract=contract,
            )
        except ReportingGroundingError:
            continue
        items.append(item)
    return items


def collect_report_connections(
    current: ReportArtifact,
    archived: Sequence[ReportArtifact],
    *,
    contract: ConnectionsContract | None = None,
) -> ReportConnections:
    """Project bounded 30-day cross-report source connections for ``current``."""
    active_contract = contract or load_connections_contract()
    current_items = _items_from_artifact(current, active_contract)
    if not current_items:
        return ReportConnections(
            report_date=current.report_date,
            window_days=active_contract.window_days,
            archive_dates_scanned=(),
            prior_items_scanned=0,
            epistemic_disclosure=active_contract.epistemic_disclosure,
            connections_by_source={},
        )

    prior_reports = sorted(
        (
            artifact
            for artifact in archived
            if artifact.schema_version == 5
            and isinstance(artifact.source_coverage, dict)
            and active_contract.min_days_apart
            <= (current.report_date - artifact.report_date).days
            <= active_contract.window_days
        ),
        key=lambda artifact: artifact.report_date,
    )

    # Deduplicate prior items by normalized URL. When the same article appears
    # across consecutive daily reports, keep its earliest cited appearance (or
    # earliest appearance overall if never cited in a finding).
    prior_by_url: dict[str, ConnectionItem] = {}
    scanned_dates: list[date] = []
    for report in prior_reports:
        scanned_dates.append(report.report_date)
        for item in _items_from_artifact(report, active_contract):
            existing = prior_by_url.get(item.url)
            if existing is None:
                prior_by_url[item.url] = item
                continue
            existing_cited = bool(existing.cited_finding_slugs)
            candidate_cited = bool(item.cited_finding_slugs)
            if candidate_cited and not existing_cited:
                prior_by_url[item.url] = item

    prior_items = list(prior_by_url.values())
    if not prior_items:
        return ReportConnections(
            report_date=current.report_date,
            window_days=active_contract.window_days,
            archive_dates_scanned=tuple(scanned_dates),
            prior_items_scanned=0,
            epistemic_disclosure=active_contract.epistemic_disclosure,
            connections_by_source={},
        )

    # Compute 30-day corpus anchor document frequencies across unique URLs.
    corpus_by_url: dict[str, ConnectionItem] = dict(prior_by_url)
    for item in current_items:
        corpus_by_url.setdefault(item.url, item)
    corpus_size = len(corpus_by_url)
    anchor_doc_counts: dict[str, int] = {}
    for item in corpus_by_url.values():
        for anchor_key in item.all_anchors:
            anchor_doc_counts[anchor_key] = anchor_doc_counts.get(anchor_key, 0) + 1

    basis_rank = {
        basis: index for index, basis in enumerate(active_contract.basis_priority)
    }
    connections_by_source: dict[str, tuple[SourceConnection, ...]] = {}
    for source_item in current_items:
        matches: list[SourceConnection] = []
        for target_item in prior_items:
            evaluation = evaluate_connection(
                source_item,
                target_item,
                corpus_size=corpus_size,
                anchor_doc_counts=anchor_doc_counts,
                contract=active_contract,
            )
            if evaluation.connected and evaluation.connection is not None:
                matches.append(evaluation.connection)
        if not matches:
            continue
        matches.sort(
            key=lambda conn: (
                basis_rank.get(conn.basis, len(basis_rank)),
                conn.days_apart,
                -len(conn.shared_terms),
                -len(conn.corroborating_terms),
                conn.target_report_date.isoformat(),
                conn.target_key,
            )
        )
        connections_by_source[source_item.source_key] = tuple(
            matches[: active_contract.max_connections_per_item]
        )

    return ReportConnections(
        report_date=current.report_date,
        window_days=active_contract.window_days,
        archive_dates_scanned=tuple(scanned_dates),
        prior_items_scanned=len(prior_items),
        epistemic_disclosure=active_contract.epistemic_disclosure,
        connections_by_source=connections_by_source,
    )
