"""Fail-closed parser and optional RSS enrichment for SentryDigest digest-bundle-v1."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
import hashlib
import json
import re
from typing import Any
from urllib.parse import urlsplit

from .article_policy import contains_virtual_event_tag, is_virtual_event_promotion
from .reporting import (
    ReportingGroundingError,
    normalize_reporting_url,
    reporting_fragment,
)

SCHEMA_VERSION = 1
ISO_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SHA256_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$")
REPORTING_FRAGMENT_PATTERN = re.compile(r"^#reporting-[0-9a-f]{12}$")
CVE_ID_PATTERN = re.compile(r"^CVE-\d{4}-\d{4,}$")
VIRTUAL_EVENT_PHRASE_PATTERN = re.compile(
    r"virtual[\s-]+event\s+promotion", re.IGNORECASE
)


class DigestBundleError(ValueError):
    """Raised when a digest-bundle-v1 payload fails fail-closed validation."""


@dataclass(frozen=True)
class DigestBundleItem:
    url: str
    canonical_url_sha256: str
    reporting_fragment: str
    digest_item_url: str
    title: str
    summary: str
    source_name: str
    published_at: str
    categories: tuple[str, ...]
    cves: tuple[str, ...]


@dataclass(frozen=True)
class DigestBundle:
    schema_version: int
    issue_date: str
    issue_url: str
    items: tuple[DigestBundleItem, ...]

    def item_for_url(self, url: str) -> DigestBundleItem | None:
        """Look up an item by normalized reporting URL; return None if invalid or absent."""
        try:
            canonical = normalize_reporting_url(url)
        except ReportingGroundingError:
            return None
        for item in self.items:
            if item.url == canonical:
                return item
        return None


def _has_virtual_event_marker(text: str) -> bool:
    return contains_virtual_event_tag(text) or bool(
        VIRTUAL_EVENT_PHRASE_PATTERN.search(text)
    )


def _require_non_empty_str(record: Mapping[str, Any], field: str) -> str:
    value = record.get(field)
    if not isinstance(value, str) or not value.strip():
        raise DigestBundleError(
            f"digest-bundle-v1 field '{field}' must be a non-empty string"
        )
    return value.strip()


def _require_str(record: Mapping[str, Any], field: str) -> str:
    value = record.get(field)
    if not isinstance(value, str):
        raise DigestBundleError(f"digest-bundle-v1 field '{field}' must be a string")
    return value.strip()


def _validate_normalized_url(
    raw: Any, field: str, *, allow_fragment: bool = False
) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise DigestBundleError(
            f"digest-bundle-v1 field '{field}' must be a non-empty URL"
        )
    stripped = raw.strip()
    if not allow_fragment and "#" in stripped:
        raise DigestBundleError(
            f"digest-bundle-v1 field '{field}' must not contain a URL fragment"
        )
    try:
        return normalize_reporting_url(stripped)
    except ReportingGroundingError as exc:
        raise DigestBundleError(
            f"digest-bundle-v1 field '{field}' is not a safe HTTP(S) URL: {exc}"
        ) from exc


def _validate_str_list(record: Mapping[str, Any], field: str) -> tuple[str, ...]:
    raw = record.get(field)
    if not isinstance(raw, list):
        raise DigestBundleError(f"digest-bundle-v1 field '{field}' must be a list")
    values: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise DigestBundleError(
                f"digest-bundle-v1 field '{field}' entries must be non-empty strings"
            )
        values.append(entry.strip())
    return tuple(values)


def _parse_item(raw: Any, *, issue_url: str) -> DigestBundleItem:
    if not isinstance(raw, Mapping):
        raise DigestBundleError("digest-bundle-v1 item must be a JSON object")

    canonical_url = _validate_normalized_url(raw.get("url"), "url")
    expected_sha256 = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()

    raw_sha256 = raw.get("canonical_url_sha256")
    if (
        not isinstance(raw_sha256, str)
        or not SHA256_HEX_PATTERN.fullmatch(raw_sha256)
        or raw_sha256 != expected_sha256
    ):
        raise DigestBundleError(
            "digest-bundle-v1 item canonical_url_sha256 does not match normalized url"
        )

    expected_fragment = f"#{reporting_fragment(canonical_url)}"
    raw_fragment = raw.get("reporting_fragment")
    if (
        not isinstance(raw_fragment, str)
        or not REPORTING_FRAGMENT_PATTERN.fullmatch(raw_fragment)
        or raw_fragment != expected_fragment
    ):
        raise DigestBundleError(
            "digest-bundle-v1 item reporting_fragment does not match normalized url"
        )

    raw_digest_item_url = raw.get("digest_item_url")
    if not isinstance(raw_digest_item_url, str) or "#" not in raw_digest_item_url:
        raise DigestBundleError(
            "digest-bundle-v1 item digest_item_url must be an absolute HTTP(S) URL with reporting fragment"
        )
    parsed_item_url = urlsplit(raw_digest_item_url.strip())
    base_url = _validate_normalized_url(
        raw_digest_item_url.strip().split("#", 1)[0], "digest_item_url"
    )
    item_fragment = f"#{parsed_item_url.fragment}"
    if base_url != issue_url or item_fragment != expected_fragment:
        raise DigestBundleError(
            "digest-bundle-v1 item digest_item_url must match issue_url + reporting_fragment"
        )
    normalized_digest_item_url = f"{base_url}{item_fragment}"

    title = _require_non_empty_str(raw, "title")
    summary = _require_str(raw, "summary")
    source_name = _require_non_empty_str(raw, "source_name")
    published_at = _require_non_empty_str(raw, "published_at")
    categories = _validate_str_list(raw, "categories")
    cves = _validate_str_list(raw, "cves")
    for cve in cves:
        if not CVE_ID_PATTERN.fullmatch(cve):
            raise DigestBundleError(
                f"digest-bundle-v1 item contains invalid CVE identifier: {cve!r}"
            )

    if is_virtual_event_promotion(
        {"title": title, "summary": summary, "source": source_name}
    ) or any(
        _has_virtual_event_marker(text)
        for text in (title, summary, source_name, *categories)
    ):
        raise DigestBundleError(
            "digest-bundle-v1 item contains excluded virtual-event promotion marker"
        )

    return DigestBundleItem(
        url=canonical_url,
        canonical_url_sha256=raw_sha256,
        reporting_fragment=raw_fragment,
        digest_item_url=normalized_digest_item_url,
        title=title,
        summary=summary,
        source_name=source_name,
        published_at=published_at,
        categories=categories,
        cves=tuple(dict.fromkeys(cves)),
    )


def parse_digest_bundle(payload: str | bytes | Mapping[str, Any]) -> DigestBundle:
    """Parse and fail-closed validate a SentryDigest digest-bundle-v1 JSON payload."""
    data: Any
    if isinstance(payload, bytes):
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DigestBundleError(
                "digest-bundle-v1 payload is not valid UTF-8"
            ) from exc
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise DigestBundleError(
                "digest-bundle-v1 payload is not valid JSON"
            ) from exc
    elif isinstance(payload, str):
        try:
            data = json.loads(payload)
        except ValueError as exc:
            raise DigestBundleError(
                "digest-bundle-v1 payload is not valid JSON"
            ) from exc
    elif isinstance(payload, Mapping):
        data = payload
    else:
        raise DigestBundleError("digest-bundle-v1 payload must be a JSON object")

    if not isinstance(data, Mapping):
        raise DigestBundleError(
            "digest-bundle-v1 top-level payload must be a JSON object"
        )

    schema_version = data.get("schema_version")
    if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
        raise DigestBundleError(
            f"digest-bundle-v1 requires integer schema_version == {SCHEMA_VERSION}"
        )

    issue_date = data.get("issue_date")
    if not isinstance(issue_date, str) or not ISO_DATE_PATTERN.fullmatch(issue_date):
        raise DigestBundleError("digest-bundle-v1 issue_date must be YYYY-MM-DD")
    try:
        date.fromisoformat(issue_date)
    except ValueError as exc:
        raise DigestBundleError(
            "digest-bundle-v1 issue_date is not a valid calendar date"
        ) from exc

    issue_url = _validate_normalized_url(data.get("issue_url"), "issue_url")

    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        raise DigestBundleError("digest-bundle-v1 items must be a list")

    items: list[DigestBundleItem] = []
    seen_urls: set[str] = set()
    for raw_item in raw_items:
        item = _parse_item(raw_item, issue_url=issue_url)
        if item.url in seen_urls:
            raise DigestBundleError(
                f"Duplicate canonical reporting URL in digest-bundle-v1: {item.url}"
            )
        seen_urls.add(item.url)
        items.append(item)

    return DigestBundle(
        schema_version=schema_version,
        issue_date=issue_date,
        issue_url=issue_url,
        items=tuple(items),
    )


def enrich_feed_items_from_digest_bundle(
    articles: Sequence[Mapping[str, Any]], bundle: DigestBundle
) -> list[dict[str, Any]]:
    """Verify and attach canonical digest-bundle-v1 metadata onto matching RSS articles.

    Input dicts are not mutated. Unmatched articles remain intact as RSS-only items.
    """
    items_by_url = {item.url: item for item in bundle.items}
    enriched: list[dict[str, Any]] = []
    for raw_article in articles:
        if is_virtual_event_promotion(raw_article):
            continue
        article = dict(raw_article)
        link = article.get("link")
        matched: DigestBundleItem | None = None
        if isinstance(link, str) and link.strip():
            try:
                canonical_link = normalize_reporting_url(link)
            except ReportingGroundingError:
                canonical_link = ""
            if canonical_link:
                matched = items_by_url.get(canonical_link)

        if matched is not None:
            article["canonical_url"] = matched.url
            article["canonical_url_sha256"] = matched.canonical_url_sha256
            article["reporting_fragment"] = matched.reporting_fragment
            article["digest_item_url"] = matched.digest_item_url
            article["digest_issue_date"] = bundle.issue_date
            article["digest_issue_url"] = bundle.issue_url
            article["digest_cves"] = list(matched.cves)
            article["digest_categories"] = list(matched.categories)
            if not article.get("title"):
                article["title"] = matched.title
            if not article.get("summary"):
                article["summary"] = matched.summary
            if not article.get("source") or article.get("source") == "Unknown Source":
                article["source"] = matched.source_name
            if not article.get("published"):
                article["published"] = matched.published_at
            if not article.get("date"):
                article["date"] = bundle.issue_date

        enriched.append(article)
    return enriched
