"""Fail-closed validation and optional RSS enrichment for digest-bundle-v1."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

import httpx
import pytest

from src.core.digest_bundle import (
    DigestBundle,
    DigestBundleError,
    DigestBundleItem,
    enrich_feed_items_from_digest_bundle,
    parse_digest_bundle,
)
from src.core.reporting import normalize_reporting_url, reporting_fragment
from src.services.fetch import SentryDigestFeedClient


def _make_item(
    url: str = "https://example.com/security/advisory",
    *,
    issue_url: str = "https://sentrydigest.ricomanifesto.com/archive/2026-12-05/",
    title: str = "Critical vendor flaw exploited in the wild",
    summary: str = "Attackers are actively exploiting CVE-2026-1234.",
    source_name: str = "Example Security",
    published_at: str = "2026-12-05T12:00:00Z",
    categories: list[str] | None = None,
    cves: list[str] | None = None,
) -> dict[str, Any]:
    canonical = normalize_reporting_url(url)
    sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    fragment = f"#{reporting_fragment(canonical)}"
    return {
        "url": canonical,
        "canonical_url_sha256": sha256,
        "reporting_fragment": fragment,
        "digest_item_url": f"{issue_url}{fragment}",
        "title": title,
        "summary": summary,
        "source_name": source_name,
        "published_at": published_at,
        "categories": categories if categories is not None else ["vulnerabilities"],
        "cves": cves if cves is not None else ["CVE-2026-1234"],
    }


def _make_bundle(
    *,
    issue_date: str = "2026-12-05",
    issue_url: str = "https://sentrydigest.ricomanifesto.com/archive/2026-12-05/",
    items: list[dict[str, Any]] | None = None,
    schema_version: Any = 1,
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "issue_date": issue_date,
        "issue_url": issue_url,
        "items": items if items is not None else [_make_item(issue_url=issue_url)],
    }


def test_parse_digest_bundle_accepts_valid_payload_from_dict_str_and_bytes():
    raw = _make_bundle()
    for candidate in (raw, json.dumps(raw), json.dumps(raw).encode("utf-8")):
        bundle = parse_digest_bundle(candidate)
        assert isinstance(bundle, DigestBundle)
        assert bundle.schema_version == 1
        assert bundle.issue_date == "2026-12-05"
        assert (
            bundle.issue_url
            == "https://sentrydigest.ricomanifesto.com/archive/2026-12-05/"
        )
        assert len(bundle.items) == 1
        item = bundle.items[0]
        assert isinstance(item, DigestBundleItem)
        assert item.url == "https://example.com/security/advisory"
        assert (
            item.canonical_url_sha256
            == hashlib.sha256(item.url.encode("utf-8")).hexdigest()
        )
        assert item.reporting_fragment == "#reporting-cc16b55febdc"
        assert (
            item.digest_item_url
            == "https://sentrydigest.ricomanifesto.com/archive/2026-12-05/#reporting-cc16b55febdc"
        )
        assert item.title == "Critical vendor flaw exploited in the wild"
        assert item.summary == "Attackers are actively exploiting CVE-2026-1234."
        assert item.source_name == "Example Security"
        assert item.published_at == "2026-12-05T12:00:00Z"
        assert item.categories == ("vulnerabilities",)
        assert item.cves == ("CVE-2026-1234",)
        assert (
            bundle.item_for_url("HTTPS://EXAMPLE.COM:443/security/advisory#frag")
            == item
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", 2),
        ("schema_version", True),
        ("schema_version", "1"),
        ("schema_version", None),
        ("issue_date", "2026-02-30"),
        ("issue_date", "2026/12/05"),
        ("issue_date", 20261205),
        ("issue_url", "ftp://sentrydigest.ricomanifesto.com/archive/2026-12-05/"),
        (
            "issue_url",
            "https://user:pass@sentrydigest.ricomanifesto.com/archive/2026-12-05/",
        ),
        ("issue_url", "/archive/2026-12-05/"),
        (
            "issue_url",
            "https://sentrydigest.ricomanifesto.com/archive/2026-12-05/#frag",
        ),
        ("items", "not-a-list"),
        ("items", {"url": "https://example.com/a"}),
    ],
)
def test_parse_digest_bundle_rejects_invalid_top_level_fields(field, value):
    payload = _make_bundle()
    payload[field] = value
    with pytest.raises(DigestBundleError):
        parse_digest_bundle(payload)


def test_parse_digest_bundle_rejects_corrupt_json_and_non_object():
    for bad in ("{not json", b"\xff\xfe", "[]", '"string"', "null"):
        with pytest.raises(DigestBundleError):
            parse_digest_bundle(bad)


def test_parse_digest_bundle_verifies_sha256_fragment_and_digest_item_url():
    tampered_hash = _make_bundle()
    tampered_hash["items"][0]["canonical_url_sha256"] = "0" * 64
    with pytest.raises(DigestBundleError, match="canonical_url_sha256"):
        parse_digest_bundle(tampered_hash)

    uppercase_hash = _make_bundle()
    uppercase_hash["items"][0]["canonical_url_sha256"] = uppercase_hash["items"][0][
        "canonical_url_sha256"
    ].upper()
    with pytest.raises(DigestBundleError, match="canonical_url_sha256"):
        parse_digest_bundle(uppercase_hash)

    tampered_fragment = _make_bundle()
    tampered_fragment["items"][0]["reporting_fragment"] = "#reporting-000000000000"
    with pytest.raises(DigestBundleError, match="reporting_fragment"):
        parse_digest_bundle(tampered_fragment)

    missing_hash_prefix = _make_bundle()
    missing_hash_prefix["items"][0]["reporting_fragment"] = "reporting-cc16b55febdc"
    with pytest.raises(DigestBundleError, match="reporting_fragment"):
        parse_digest_bundle(missing_hash_prefix)

    wrong_issue_host = _make_bundle()
    wrong_issue_host["items"][0][
        "digest_item_url"
    ] = "https://evil.example/archive/2026-12-05/#reporting-cc16b55febdc"
    with pytest.raises(DigestBundleError, match="digest_item_url"):
        parse_digest_bundle(wrong_issue_host)

    wrong_item_fragment = _make_bundle()
    wrong_item_fragment["items"][0][
        "digest_item_url"
    ] = "https://sentrydigest.ricomanifesto.com/archive/2026-12-05/#reporting-000000000000"
    with pytest.raises(DigestBundleError, match="digest_item_url"):
        parse_digest_bundle(wrong_item_fragment)


@pytest.mark.parametrize(
    "bad_url",
    [
        "javascript:alert(1)",
        "ftp://example.com/advisory",
        "https://user:secret@example.com/advisory",
        "/relative/path",
        "",
    ],
)
def test_parse_digest_bundle_rejects_unsafe_item_urls(bad_url):
    payload = _make_bundle()
    payload["items"][0]["url"] = bad_url
    with pytest.raises(DigestBundleError):
        parse_digest_bundle(payload)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("title", "[Virtual Event] Register for our annual summit"),
        ("summary", "Join our [virtual event] webinar on zero-days."),
        ("source_name", "Security Wire [Virtual Event]"),
        ("title", "Promo: virtual-event promotion for cloud conference"),
        ("categories", ["[Virtual Event]"]),
    ],
)
def test_parse_digest_bundle_rejects_virtual_event_promotions(field, value):
    payload = _make_bundle()
    payload["items"][0][field] = value
    with pytest.raises(DigestBundleError, match="virtual-event"):
        parse_digest_bundle(payload)


def test_parse_digest_bundle_rejects_duplicate_canonical_urls_and_invalid_cves():
    duplicate = _make_bundle(
        items=[
            _make_item("https://example.com/security/advisory"),
            _make_item("HTTPS://EXAMPLE.COM:443/security/advisory"),
        ]
    )
    with pytest.raises(DigestBundleError, match="[Dd]uplicate"):
        parse_digest_bundle(duplicate)

    bad_cve = _make_bundle(items=[_make_item(cves=["NOT-A-CVE"])])
    with pytest.raises(DigestBundleError, match="CVE"):
        parse_digest_bundle(bad_cve)


def test_enrich_feed_items_from_digest_bundle_matches_canonical_identity_without_mutating_inputs():
    bundle = parse_digest_bundle(
        _make_bundle(
            items=[
                _make_item(
                    "https://example.com/security/advisory",
                    title="Canonical Title",
                    summary="Canonical summary",
                    source_name="Example Security",
                    published_at="2026-12-05T12:00:00Z",
                    categories=["exploitation", "advisory"],
                    cves=["CVE-2026-1234"],
                )
            ]
        )
    )
    original_articles = [
        {
            "title": "RSS Title",
            "link": "HTTPS://EXAMPLE.COM:443/security/advisory#rss",
            "summary": "",
            "published": "",
            "source": "Unknown Source",
            "date": "",
            "content": "Existing feed body",
        },
        {
            "title": "Unmatched RSS item",
            "link": "https://other.example/story",
            "summary": "Only in RSS",
            "published": "2026-12-05T10:00:00Z",
            "source": "Other News",
            "date": "2026-12-05",
            "content": "Body",
        },
    ]

    enriched = enrich_feed_items_from_digest_bundle(original_articles, bundle)

    assert original_articles[0]["source"] == "Unknown Source"
    assert "canonical_url_sha256" not in original_articles[0]

    assert len(enriched) == 2
    first = enriched[0]
    assert first["title"] == "RSS Title"
    assert first["source"] == "Example Security"
    assert first["summary"] == "Canonical summary"
    assert first["published"] == "2026-12-05T12:00:00Z"
    assert first["date"] == "2026-12-05"
    assert first["content"] == "Existing feed body"
    assert first["canonical_url"] == "https://example.com/security/advisory"
    assert first["reporting_fragment"] == "#reporting-cc16b55febdc"
    assert (
        first["digest_item_url"]
        == "https://sentrydigest.ricomanifesto.com/archive/2026-12-05/#reporting-cc16b55febdc"
    )
    assert first["digest_cves"] == ["CVE-2026-1234"]
    assert first["digest_categories"] == ["exploitation", "advisory"]

    assert enriched[1] == original_articles[1]


def test_feed_client_optional_digest_bundle_enriches_on_200_and_fails_open_on_404():
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>SentryDigest</title>
    <item>
      <title>Critical vendor flaw exploited in the wild</title>
      <link>https://example.com/security/advisory</link>
      <description>Summary text</description>
      <dc:source>Example Security</dc:source>
      <dc:date>2026-12-05</dc:date>
    </item>
  </channel>
</rss>"""
    bundle_json = json.dumps(_make_bundle())
    seen_urls: list[str] = []

    def handler_ok(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if str(request.url).endswith("feed.xml"):
            return httpx.Response(200, text=rss_xml)
        if str(request.url).endswith("digest-bundle.json"):
            return httpx.Response(200, text=bundle_json)
        return httpx.Response(404)

    client_ok = SentryDigestFeedClient(
        "https://sentrydigest.ricomanifesto.com/feed.xml",
        digest_bundle_url="https://sentrydigest.ricomanifesto.com/digest-bundle.json",
        transport=httpx.MockTransport(handler_ok),
    )
    articles = asyncio.run(client_ok.fetch_articles())
    assert seen_urls == [
        "https://sentrydigest.ricomanifesto.com/feed.xml",
        "https://sentrydigest.ricomanifesto.com/digest-bundle.json",
    ]
    assert len(articles) == 1
    assert articles[0]["reporting_fragment"] == "#reporting-cc16b55febdc"
    assert articles[0]["digest_cves"] == ["CVE-2026-1234"]

    # 404 on digest-bundle.json fails open to RSS-only cleanly.
    def handler_404(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("feed.xml"):
            return httpx.Response(200, text=rss_xml)
        return httpx.Response(404, text="Not found")

    client_404 = SentryDigestFeedClient(
        "https://sentrydigest.ricomanifesto.com/feed.xml",
        digest_bundle_url="https://sentrydigest.ricomanifesto.com/digest-bundle.json",
        transport=httpx.MockTransport(handler_404),
    )
    fallback_articles = asyncio.run(client_404.fetch_articles())
    assert len(fallback_articles) == 1
    assert "canonical_url_sha256" not in fallback_articles[0]

    # Default unconfigured client never fetches digest-bundle.json.
    unconfigured_urls: list[str] = []

    def handler_default(request: httpx.Request) -> httpx.Response:
        unconfigured_urls.append(str(request.url))
        return httpx.Response(200, text=rss_xml)

    client_default = SentryDigestFeedClient(
        "https://sentrydigest.ricomanifesto.com/feed.xml",
        transport=httpx.MockTransport(handler_default),
    )
    default_articles = asyncio.run(client_default.fetch_articles())
    assert unconfigured_urls == ["https://sentrydigest.ricomanifesto.com/feed.xml"]
    assert len(default_articles) == 1
    assert "canonical_url_sha256" not in default_articles[0]


def test_feed_client_digest_bundle_rejects_private_url_and_tampered_payload():
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><item>
  <title>Advisory</title>
  <link>https://example.com/security/advisory</link>
</item></channel></rss>"""

    tampered = _make_bundle()
    tampered["items"][0]["canonical_url_sha256"] = "f" * 64

    def handler_tampered(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("feed.xml"):
            return httpx.Response(200, text=rss_xml)
        return httpx.Response(200, text=json.dumps(tampered))

    client_tampered = SentryDigestFeedClient(
        "https://sentrydigest.ricomanifesto.com/feed.xml",
        digest_bundle_url="https://sentrydigest.ricomanifesto.com/digest-bundle.json",
        transport=httpx.MockTransport(handler_tampered),
    )
    with pytest.raises(DigestBundleError):
        asyncio.run(client_tampered.fetch_articles())

    client_private = SentryDigestFeedClient(
        "https://sentrydigest.ricomanifesto.com/feed.xml",
        digest_bundle_url="http://127.0.0.1/digest-bundle.json",
        transport=httpx.MockTransport(handler_tampered),
    )
    with pytest.raises(ValueError):
        asyncio.run(client_private.fetch_articles())


def test_workflow_fetch_articles_wires_optional_rss_digest_bundle_url(monkeypatch):
    from src.core import workflow

    captured: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class StubFeedClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured.append((args, kwargs))

        async def fetch_articles(self) -> list[dict[str, Any]]:
            return []

    monkeypatch.setattr(workflow, "SentryDigestFeedClient", StubFeedClient)

    # Unconfigured: preserves exact single-arg call with no digest_bundle_url.
    state_default: Any = {
        "articles": [],
        "filtered_articles": [],
        "analysis_results": {},
        "config": {"feed_url": "https://sentrydigest.ricomanifesto.com/feed.xml"},
        "status": "started",
    }
    asyncio.run(workflow.fetch_articles(state_default))
    assert captured[-1] == (
        ("https://sentrydigest.ricomanifesto.com/feed.xml",),
        {},
    )

    # Configured under rss.digest_bundle_url: forwards digest_bundle_url cleanly.
    state_configured: Any = {
        "articles": [],
        "filtered_articles": [],
        "analysis_results": {},
        "config": {
            "feed_url": "https://sentrydigest.ricomanifesto.com/feed.xml",
            "rss": {
                "digest_bundle_url": "https://sentrydigest.ricomanifesto.com/digest-bundle.json"
            },
        },
        "status": "started",
    }
    asyncio.run(workflow.fetch_articles(state_configured))
    assert captured[-1] == (
        ("https://sentrydigest.ricomanifesto.com/feed.xml",),
        {
            "digest_bundle_url": "https://sentrydigest.ricomanifesto.com/digest-bundle.json"
        },
    )
