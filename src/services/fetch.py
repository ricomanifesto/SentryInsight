from __future__ import annotations

import asyncio
from datetime import datetime
import logging
from typing import Any, Dict, List

import feedparser
import httpx

from .article_content import extract_article_content, normalize_feed_content
from .public_fetch import Resolver, fetch_public_text, validate_public_url
from ..core.article_policy import (
    exclude_virtual_event_promotions,
    is_virtual_event_promotion,
)
from ..core.digest_bundle import (
    DigestBundle,
    DigestBundleError,
    enrich_feed_items_from_digest_bundle,
    parse_digest_bundle,
)
from ..core.exploitation_signals import (
    ExploitationSignalsError,
    ExploitationSignalsSnapshot,
    parse_exploitation_signals,
)

logger = logging.getLogger(__name__)

# Article pages come from a few publisher hosts; stay browser-polite.
ARTICLE_FETCH_CONCURRENCY = 6
MAX_FEED_BYTES = 5 * 1024 * 1024
MAX_DIGEST_BUNDLE_BYTES = 5 * 1024 * 1024
MAX_ARTICLE_BYTES = 2 * 1024 * 1024
FEED_TIMEOUT_SECONDS = 30.0
DIGEST_BUNDLE_TIMEOUT_SECONDS = 30.0
ARTICLE_TIMEOUT_SECONDS = 10.0
MAX_REDIRECTS = 3

_REAL_ASYNC_CLIENT = httpx.AsyncClient


class SentryDigestFeedClient:
    """
    Client for fetching articles from the SentryDigest RSS feed.
    """

    def __init__(
        self,
        feed_url: str,
        *,
        digest_bundle_url: str | None = None,
        cve_signals_url: str | None = None,
        resolver: Resolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        """
        Initialize the fetcher with the feed URL

        Args:
            feed_url: URL of the SentryDigest RSS feed
            digest_bundle_url: Optional URL of the SentryDigest digest-bundle-v1 JSON sidecar
            cve_signals_url: Optional URL of the SentryDigest exploitation-signals-v1 JSON sidecar
            resolver: Optional async DNS resolver override for testing
            transport: Optional httpx transport override for testing
        """
        self.feed_url = feed_url
        self.digest_bundle_url = (
            digest_bundle_url.strip()
            if isinstance(digest_bundle_url, str) and digest_bundle_url.strip()
            else None
        )
        self.cve_signals_url = (
            cve_signals_url.strip()
            if isinstance(cve_signals_url, str) and cve_signals_url.strip()
            else None
        )
        self.client: Any = None
        self._resolver = resolver
        self._transport = transport

    async def _parse_feed_text(self, feed_text: str) -> List[Dict[str, Any]]:
        feed = await asyncio.to_thread(feedparser.parse, feed_text)
        # Inspect original text before feedparser's HTML rewriting can lose
        # HTML5 entities. Only the normal sanitized parse supplies retained data.
        original_feed = await asyncio.to_thread(
            feedparser.parse,
            feed_text,
            sanitize_html=False,
            resolve_relative_uris=False,
        )
        articles = []
        for entry, original_entry in zip(
            feed.entries, original_feed.entries, strict=True
        ):
            if is_virtual_event_promotion(original_entry):
                continue
            articles.append(
                {
                    "title": entry.get("title", ""),
                    "link": entry.get("link", ""),
                    "summary": entry.get("description", ""),
                    "published": entry.get("published", ""),
                    "source": entry.get("dc_source", "Unknown Source"),
                    "date": entry.get("dc_date", datetime.now().strftime("%Y-%m-%d")),
                    "content": entry.get("content", ""),
                }
            )
        return exclude_virtual_event_promotions(articles)

    async def _fetch_articles_with_client(self, client: Any) -> List[Dict[str, Any]]:
        response = await client.get(self.feed_url)
        response.raise_for_status()
        return await self._parse_feed_text(response.text)

    async def fetch_digest_bundle(self) -> DigestBundle | None:
        """Fetch and validate an optional digest-bundle-v1 sidecar.

        Fails open (returns None) when unconfigured or when the sidecar returns
        HTTP 404; fails closed on unsafe URLs, truncation, or invalid payloads.
        """
        if not self.digest_bundle_url:
            return None

        if self.client is not None:
            response = await self.client.get(self.digest_bundle_url)
            if getattr(response, "status_code", 200) == 404:
                logger.info(
                    "Digest bundle sidecar not found (404); falling back to RSS-only"
                )
                return None
            response.raise_for_status()
            bundle_text = response.text
        elif httpx.AsyncClient is not _REAL_ASYNC_CLIENT:
            validate_public_url(self.digest_bundle_url)
            async with httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                timeout=DIGEST_BUNDLE_TIMEOUT_SECONDS,
            ) as client:
                response = await client.get(self.digest_bundle_url)
                if getattr(response, "status_code", 200) == 404:
                    logger.info(
                        "Digest bundle sidecar not found (404); falling back to RSS-only"
                    )
                    return None
                response.raise_for_status()
                bundle_text = response.text
        else:
            try:
                bundle_text, truncated = await fetch_public_text(
                    self.digest_bundle_url,
                    max_bytes=MAX_DIGEST_BUNDLE_BYTES,
                    timeout=DIGEST_BUNDLE_TIMEOUT_SECONDS,
                    max_redirects=MAX_REDIRECTS,
                    resolver=self._resolver,
                    transport=self._transport,
                )
            except ValueError as exc:
                if str(exc) == "Unexpected HTTP status 404":
                    logger.info(
                        "Digest bundle sidecar not found (404); falling back to RSS-only"
                    )
                    return None
                raise
            if truncated:
                raise DigestBundleError(
                    f"Digest bundle response exceeded {MAX_DIGEST_BUNDLE_BYTES} bytes and was truncated"
                )

        return parse_digest_bundle(bundle_text)

    async def fetch_exploitation_signals(self) -> ExploitationSignalsSnapshot | None:
        """Fetch and validate an optional exploitation-signals-v1 sidecar.

        Fails open (returns None) when unconfigured or when the sidecar returns
        HTTP 404; fails closed on unsafe URLs, truncation, or invalid payloads.
        """
        if not self.cve_signals_url:
            return None

        if self.client is not None:
            response = await self.client.get(self.cve_signals_url)
            if getattr(response, "status_code", 200) == 404:
                logger.info(
                    "Exploitation signals sidecar not found (404); continuing without signals"
                )
                return None
            response.raise_for_status()
            signals_text = response.text
        elif httpx.AsyncClient is not _REAL_ASYNC_CLIENT:
            validate_public_url(self.cve_signals_url)
            async with httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                timeout=DIGEST_BUNDLE_TIMEOUT_SECONDS,
            ) as client:
                response = await client.get(self.cve_signals_url)
                if getattr(response, "status_code", 200) == 404:
                    logger.info(
                        "Exploitation signals sidecar not found (404); continuing without signals"
                    )
                    return None
                response.raise_for_status()
                signals_text = response.text
        else:
            try:
                signals_text, truncated = await fetch_public_text(
                    self.cve_signals_url,
                    max_bytes=MAX_DIGEST_BUNDLE_BYTES,
                    timeout=DIGEST_BUNDLE_TIMEOUT_SECONDS,
                    max_redirects=MAX_REDIRECTS,
                    resolver=self._resolver,
                    transport=self._transport,
                )
            except ValueError as exc:
                if str(exc) == "Unexpected HTTP status 404":
                    logger.info(
                        "Exploitation signals sidecar not found (404); continuing without signals"
                    )
                    return None
                raise
            if truncated:
                raise ExploitationSignalsError(
                    f"Exploitation signals response exceeded {MAX_DIGEST_BUNDLE_BYTES} bytes and was truncated"
                )

        return parse_exploitation_signals(signals_text)

    async def fetch_articles(self) -> List[Dict[str, Any]]:
        """
        Fetch articles from SentryDigest RSS feed

        Returns:
            List of articles with basic metadata
        """
        logger.info(f"Fetching articles from {self.feed_url}")

        try:
            if self.client is not None:
                articles = await self._fetch_articles_with_client(self.client)
            elif httpx.AsyncClient is not _REAL_ASYNC_CLIENT:
                validate_public_url(self.feed_url)
                async with httpx.AsyncClient(
                    follow_redirects=False,
                    trust_env=False,
                    timeout=FEED_TIMEOUT_SECONDS,
                ) as client:
                    articles = await self._fetch_articles_with_client(client)
            else:
                feed_text, truncated = await fetch_public_text(
                    self.feed_url,
                    max_bytes=MAX_FEED_BYTES,
                    timeout=FEED_TIMEOUT_SECONDS,
                    max_redirects=MAX_REDIRECTS,
                    resolver=self._resolver,
                    transport=self._transport,
                )
                if truncated:
                    raise ValueError(
                        f"RSS feed response exceeded {MAX_FEED_BYTES} bytes and was truncated"
                    )
                articles = await self._parse_feed_text(feed_text)

            if self.digest_bundle_url:
                bundle = await self.fetch_digest_bundle()
                if bundle is not None:
                    articles = enrich_feed_items_from_digest_bundle(articles, bundle)

            logger.info(f"Extracted {len(articles)} articles from feed")
            return articles

        except Exception as e:
            logger.error(f"Error fetching articles: {e}")
            raise

    async def enrich_article_content(
        self, articles: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        Enrich articles with full content

        Article pages are fetched concurrently (bounded by
        ``ARTICLE_FETCH_CONCURRENCY``); results keep the input order and each
        article keeps its own feed-content fallback.

        Args:
            articles: List of article dictionaries

        Returns:
            Enriched list of articles with full content
        """
        logger.info(f"Enriching {len(articles)} articles with content")

        prepared = [self._prepare_article(article) for article in articles]
        pending = [
            (article, fallback)
            for article, fallback in prepared
            if article is not None and fallback is not None
        ]
        dropped: set[int] = set()
        # Open a client only when some article still needs its page.
        if pending:
            semaphore = asyncio.Semaphore(ARTICLE_FETCH_CONCURRENCY)
            if httpx.AsyncClient is not _REAL_ASYNC_CLIENT:
                timeout = httpx.Timeout(ARTICLE_TIMEOUT_SECONDS, connect=5.0)
                async with httpx.AsyncClient(
                    timeout=timeout,
                    follow_redirects=False,
                    trust_env=False,
                ) as client:
                    kept = await asyncio.gather(
                        *(
                            self._fetch_article(client, semaphore, article, fallback)
                            for article, fallback in pending
                        )
                    )
            else:
                kept = await asyncio.gather(
                    *(
                        self._fetch_article_public(semaphore, article, fallback)
                        for article, fallback in pending
                    )
                )
            dropped = {
                id(article) for (article, _), keep in zip(pending, kept) if not keep
            }
        enriched_articles = [
            article
            for article, _ in prepared
            if article is not None and id(article) not in dropped
        ]

        logger.info(f"Enriched {len(enriched_articles)} articles with content")
        return enriched_articles

    def _prepare_article(
        self, article: Dict[str, Any]
    ) -> tuple[Dict[str, Any] | None, str | None]:
        """Return the article (None if excluded) and its fallback when it needs a fetch."""
        if is_virtual_event_promotion(article):
            return None, None
        logger.info(f"Enriching article: {article.get('title', '')}")

        # Skip if the article already has content
        if article.get("content_kind") == "article" and article.get("content"):
            return article, None

        # Keep the complete feed body if static article retrieval fails.
        full_content = normalize_feed_content(article.get("content"))
        if not full_content:
            full_content = "# " + article.get("title", "") + "\n"

        # Add summary if available
        if not article.get("content") and article.get("summary"):
            full_content += normalize_feed_content(article["summary"]) + "\n"

        article["content_kind"] = "feed"
        article["source_links"] = []
        if not article.get("link", ""):
            article["content"] = full_content
            return article, None
        return article, full_content

    async def _fetch_article(
        self,
        client: Any,
        semaphore: asyncio.Semaphore,
        article: Dict[str, Any],
        full_content: str,
    ) -> bool:
        """Fill article-owned content in place; False if it is now excluded."""
        article_link = article["link"]
        try:
            validate_public_url(article_link)
            async with semaphore:
                logger.info(f"Fetching full content for: {article_link}")
                response = await client.get(article_link)

            if response.status_code == 200:
                extracted = await asyncio.to_thread(
                    extract_article_content, response.text, article_link
                )
                article["content"] = extracted.text or full_content
                article["content_kind"] = "article" if extracted.text else "feed"
                article["source_links"] = list(extracted.links)
            else:
                # Use what we have if we can't fetch the full article
                logger.warning(f"Could not fetch full content: {response.status_code}")
                article["content"] = full_content
        except Exception as e:
            logger.warning(f"Error fetching full content: {e}")
            # Fall back to summary if error occurs
            article["content"] = full_content

        return not is_virtual_event_promotion(article)

    async def _fetch_article_public(
        self,
        semaphore: asyncio.Semaphore,
        article: Dict[str, Any],
        full_content: str,
    ) -> bool:
        """Fetch article content via the hardened public-fetch helper."""
        article_link = article["link"]
        try:
            async with semaphore:
                logger.info(f"Fetching full content for: {article_link}")
                text, truncated = await fetch_public_text(
                    article_link,
                    max_bytes=MAX_ARTICLE_BYTES,
                    timeout=ARTICLE_TIMEOUT_SECONDS,
                    max_redirects=MAX_REDIRECTS,
                    resolver=self._resolver,
                    transport=self._transport,
                )

            if truncated:
                logger.warning(
                    "Article response exceeded %d bytes; retaining feed content",
                    MAX_ARTICLE_BYTES,
                )
                article["content"] = full_content
            else:
                extracted = await asyncio.to_thread(
                    extract_article_content, text, article_link
                )
                article["content"] = extracted.text or full_content
                article["content_kind"] = "article" if extracted.text else "feed"
                article["source_links"] = list(extracted.links)
        except Exception as e:
            logger.warning(f"Error fetching full content: {e}")
            article["content"] = full_content

        return not is_virtual_event_promotion(article)
