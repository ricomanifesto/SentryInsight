from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import math
import random
import socket
import time
from typing import Any, Dict, List

import feedparser
import httpx

from .article_content import extract_article_content, normalize_feed_content
from .public_fetch import (
    PublicFetchStatusError,
    Resolver,
    fetch_public_text,
    validate_public_url,
)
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
from ..core.reporting import ReportingGroundingError, normalize_reporting_url

logger = logging.getLogger(__name__)

# Article pages come from a few publisher hosts; stay browser-polite.
ARTICLE_FETCH_CONCURRENCY = 6
ARTICLE_HOST_CONCURRENCY = 2
ARTICLE_HOST_FAILURE_THRESHOLD = 2
MAX_FEED_BYTES = 5 * 1024 * 1024
MAX_DIGEST_BUNDLE_BYTES = 5 * 1024 * 1024
MAX_ARTICLE_BYTES = 2 * 1024 * 1024
FEED_TIMEOUT_SECONDS = 30.0
DIGEST_BUNDLE_TIMEOUT_SECONDS = 30.0
ARTICLE_TIMEOUT_SECONDS = 10.0
ENRICHMENT_TIMEOUT_SECONDS = 30.0
MAX_REDIRECTS = 3
FEED_FETCH_MAX_ATTEMPTS = 2
FEED_RETRY_BASE_DELAY_SECONDS = 0.5
FEED_RETRY_MIN_REMAINING_SECONDS = 1.0
TRANSIENT_HTTP_STATUS_CODES = frozenset({429, 502, 503, 504})
TRANSIENT_GAI_ERRNOS = frozenset(
    errno
    for errno in (
        getattr(socket, "EAI_AGAIN", None),
        getattr(socket, "EAI_FAIL", None),
    )
    if errno is not None
)

_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _default_now() -> datetime:
    return datetime.now(timezone.utc)


def _default_jitter(base_delay: float) -> float:
    return base_delay * random.uniform(0.8, 1.2)


def _longest_retry_after(
    headers: Iterable[str], *, now: Callable[[], datetime]
) -> float | None:
    """Return the longest usable wait. Pass each repeated header on its own."""
    waits = [_parse_retry_after(header, now=now) for header in headers]
    return max((wait for wait in waits if wait is not None), default=None)


def _parse_retry_after(
    header_value: str, *, now: Callable[[], datetime]
) -> float | None:
    raw = header_value.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        seconds = None
    if seconds is not None:
        return seconds if math.isfinite(seconds) and seconds >= 0.0 else None
    try:
        retry_at = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    current = now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    delta = (
        retry_at.astimezone(timezone.utc) - current.astimezone(timezone.utc)
    ).total_seconds()
    return max(0.0, delta)


def _retryable_fetch_failure(
    exc: Exception, *, now: Callable[[], datetime]
) -> tuple[bool, float | None]:
    if isinstance(exc, PublicFetchStatusError):
        if exc.status_code not in TRANSIENT_HTTP_STATUS_CODES:
            return False, None
        return True, _longest_retry_after(exc.retry_after, now=now)
    if isinstance(exc, httpx.HTTPStatusError):
        if exc.response.status_code not in TRANSIENT_HTTP_STATUS_CODES:
            return False, None
        headers = exc.response.headers.get_list("retry-after")
        return True, _longest_retry_after(headers, now=now)
    if isinstance(
        exc,
        (
            TimeoutError,
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.ReadError,
            httpx.RemoteProtocolError,
            ConnectionResetError,
        ),
    ):
        return True, None
    if isinstance(exc, socket.gaierror):
        return exc.errno in TRANSIENT_GAI_ERRNOS, None
    return False, None


def _normalized_host(link: str) -> str:
    try:
        host = httpx.URL(link).host
    except httpx.InvalidURL:
        return ""
    return host.rstrip(".").lower() if host else ""


def _usable_links(links: Iterable[str]) -> list[str]:
    """Drop links the reporting catalog rejects, since one would fail the whole run."""
    usable = []
    for link in links:
        try:
            normalize_reporting_url(link)
        except ReportingGroundingError:
            continue
        usable.append(link)
    return usable


@dataclass
class _EnrichmentState:
    global_semaphore: asyncio.Semaphore
    deadline: float
    host_semaphores: dict[str, asyncio.Semaphore] = field(default_factory=dict)
    host_failures: dict[str, int] = field(default_factory=dict)
    tripped_hosts: set[str] = field(default_factory=set)

    def semaphore_for(self, host: str) -> asyncio.Semaphore:
        semaphore = self.host_semaphores.get(host)
        if semaphore is None:
            semaphore = asyncio.Semaphore(ARTICLE_HOST_CONCURRENCY)
            self.host_semaphores[host] = semaphore
        return semaphore

    def record_success(self, host: str) -> None:
        if host:
            self.host_failures[host] = 0

    def record_failure(self, host: str, *, status_code: int | None = None) -> None:
        if not host:
            return
        if status_code == 429:
            self.tripped_hosts.add(host)
            return
        if status_code is not None and status_code < 500:
            return
        failures = self.host_failures.get(host, 0) + 1
        self.host_failures[host] = failures
        if failures >= ARTICLE_HOST_FAILURE_THRESHOLD:
            self.tripped_hosts.add(host)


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
        now: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        jitter: Callable[[float], float] | None = None,
    ):
        """
        Initialize the fetcher with the feed URL

        Args:
            feed_url: URL of the SentryDigest RSS feed
            digest_bundle_url: Optional URL of the SentryDigest digest-bundle-v1 JSON sidecar
            cve_signals_url: Optional URL of the SentryDigest exploitation-signals-v1 JSON sidecar
            resolver: Optional async DNS resolver override for testing
            transport: Optional httpx transport override for testing
            now: Optional UTC clock override for deterministic date fallback and Retry-After
            monotonic: Optional monotonic clock override for deterministic deadlines
            sleep: Optional async sleep override for deterministic retry backoff tests
            jitter: Optional backoff jitter function for deterministic retry tests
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
        self._now: Callable[[], datetime] = now or _default_now
        self._monotonic: Callable[[], float] = monotonic or time.monotonic
        self._sleep: Callable[[float], Awaitable[None]] = sleep or asyncio.sleep
        self._jitter: Callable[[float], float] = jitter or _default_jitter

    async def _fetch_public_text_with_retry(
        self, url: str, *, max_bytes: int, timeout: float
    ) -> tuple[str, bool]:
        deadline = self._monotonic() + timeout
        for attempt in range(1, FEED_FETCH_MAX_ATTEMPTS + 1):
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise TimeoutError("Fetch time budget exhausted")
            try:
                return await fetch_public_text(
                    url,
                    max_bytes=max_bytes,
                    timeout=remaining,
                    max_redirects=MAX_REDIRECTS,
                    resolver=self._resolver,
                    transport=self._transport,
                )
            except Exception as exc:
                retryable, retry_after = _retryable_fetch_failure(exc, now=self._now)
                if not retryable or attempt >= FEED_FETCH_MAX_ATTEMPTS:
                    raise
                delay = max(0.0, self._jitter(FEED_RETRY_BASE_DELAY_SECONDS))
                if retry_after is not None:
                    delay = max(delay, retry_after)
                remaining_after = deadline - self._monotonic()
                if remaining_after < delay + FEED_RETRY_MIN_REMAINING_SECONDS:
                    raise
                await self._sleep(delay)
        raise AssertionError("unreachable")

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
                    "date": entry.get(
                        "dc_date",
                        self._now().astimezone(timezone.utc).strftime("%Y-%m-%d"),
                    ),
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
                bundle_text, truncated = await self._fetch_public_text_with_retry(
                    self.digest_bundle_url,
                    max_bytes=MAX_DIGEST_BUNDLE_BYTES,
                    timeout=DIGEST_BUNDLE_TIMEOUT_SECONDS,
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
                signals_text, truncated = await self._fetch_public_text_with_retry(
                    self.cve_signals_url,
                    max_bytes=MAX_DIGEST_BUNDLE_BYTES,
                    timeout=DIGEST_BUNDLE_TIMEOUT_SECONDS,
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
                feed_text, truncated = await self._fetch_public_text_with_retry(
                    self.feed_url,
                    max_bytes=MAX_FEED_BYTES,
                    timeout=FEED_TIMEOUT_SECONDS,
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
            for article, fallback in pending:
                article["content"] = fallback
            enrichment_timeout = ENRICHMENT_TIMEOUT_SECONDS
            state = _EnrichmentState(
                global_semaphore=asyncio.Semaphore(ARTICLE_FETCH_CONCURRENCY),
                deadline=self._monotonic() + enrichment_timeout,
            )
            if httpx.AsyncClient is not _REAL_ASYNC_CLIENT:
                timeout = httpx.Timeout(ARTICLE_TIMEOUT_SECONDS, connect=5.0)
                async with httpx.AsyncClient(
                    timeout=timeout,
                    follow_redirects=False,
                    trust_env=False,
                ) as client:
                    kept = await self._run_enrichment_tasks(
                        [
                            asyncio.create_task(
                                self._fetch_article(client, state, article, fallback)
                            )
                            for article, fallback in pending
                        ],
                        pending,
                        enrichment_timeout,
                    )
            else:
                kept = await self._run_enrichment_tasks(
                    [
                        asyncio.create_task(
                            self._fetch_article_public(state, article, fallback)
                        )
                        for article, fallback in pending
                    ],
                    pending,
                    enrichment_timeout,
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

    async def _run_enrichment_tasks(
        self,
        tasks: list[asyncio.Task[bool]],
        pending: list[tuple[Dict[str, Any], str]],
        enrichment_timeout: float,
    ) -> list[bool]:
        try:
            async with asyncio.timeout(enrichment_timeout):
                return list(await asyncio.gather(*tasks))
        except TimeoutError:
            logger.warning(
                "Article enrichment deadline (%.1fs) reached; retaining feed fallbacks",
                enrichment_timeout,
            )
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            kept: list[bool] = []
            for task, (article, fallback) in zip(tasks, pending, strict=True):
                if task.done() and not task.cancelled() and task.exception() is None:
                    kept.append(task.result())
                else:
                    article["content"] = fallback
                    article["content_kind"] = "feed"
                    article["source_links"] = []
                    kept.append(not is_virtual_event_promotion(article))
            return kept

    async def _run_host_bounded_fetch(
        self,
        state: _EnrichmentState,
        host: str,
        loader: Callable[[float], Awaitable[Any]],
    ) -> tuple[bool, Any]:
        """Run ``loader(remaining)`` under per-host bulkhead, circuit breaker, and deadline."""
        if host and host in state.tripped_hosts:
            return False, None
        async with state.semaphore_for(host):
            if host and host in state.tripped_hosts:
                return False, None
            async with state.global_semaphore:
                if host and host in state.tripped_hosts:
                    return False, None
                remaining = state.deadline - self._monotonic()
                if remaining <= 0:
                    return False, None
                return True, await loader(remaining)

    async def _fetch_article(
        self,
        client: Any,
        state: _EnrichmentState,
        article: Dict[str, Any],
        full_content: str,
    ) -> bool:
        """Fill article-owned content in place; False if it is now excluded."""
        article_link = article["link"]
        host = _normalized_host(article_link)
        try:
            validate_public_url(article_link)
            ran, response = await self._run_host_bounded_fetch(
                state,
                host,
                lambda _remaining: self._get_article_with_client(client, article_link),
            )
            if not ran:
                article["content"] = full_content
                return not is_virtual_event_promotion(article)

            if response.status_code == 200:
                state.record_success(host)
                extracted = await asyncio.to_thread(
                    extract_article_content, response.text, article_link
                )
                article["content"] = extracted.text or full_content
                article["content_kind"] = "article" if extracted.text else "feed"
                article["source_links"] = _usable_links(extracted.links)
            else:
                state.record_failure(host, status_code=response.status_code)
                # Use what we have if we can't fetch the full article
                logger.warning(f"Could not fetch full content: {response.status_code}")
                article["content"] = full_content
        except asyncio.CancelledError:
            article["content"] = full_content
            raise
        except Exception as e:
            status_code = (
                e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
            )
            state.record_failure(host, status_code=status_code)
            logger.warning(f"Error fetching full content: {e}")
            # Fall back to summary if error occurs
            article["content"] = full_content

        return not is_virtual_event_promotion(article)

    async def _get_article_with_client(self, client: Any, article_link: str) -> Any:
        logger.info(f"Fetching full content for: {article_link}")
        return await client.get(article_link)

    async def _fetch_article_public(
        self,
        state: _EnrichmentState,
        article: Dict[str, Any],
        full_content: str,
    ) -> bool:
        """Fetch article content via the hardened public-fetch helper."""
        article_link = article["link"]
        host = _normalized_host(article_link)
        try:
            ran, fetched = await self._run_host_bounded_fetch(
                state,
                host,
                lambda remaining: self._get_article_public(article_link, remaining),
            )
            if not ran:
                article["content"] = full_content
                return not is_virtual_event_promotion(article)

            text, truncated = fetched
            state.record_success(host)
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
                article["source_links"] = _usable_links(extracted.links)
        except asyncio.CancelledError:
            article["content"] = full_content
            raise
        except Exception as e:
            status_code = (
                e.status_code if isinstance(e, PublicFetchStatusError) else None
            )
            state.record_failure(host, status_code=status_code)
            logger.warning(f"Error fetching full content: {e}")
            article["content"] = full_content

        return not is_virtual_event_promotion(article)

    async def _get_article_public(
        self, article_link: str, remaining: float
    ) -> tuple[str, bool]:
        logger.info(f"Fetching full content for: {article_link}")
        return await fetch_public_text(
            article_link,
            max_bytes=MAX_ARTICLE_BYTES,
            timeout=min(ARTICLE_TIMEOUT_SECONDS, remaining),
            max_redirects=MAX_REDIRECTS,
            resolver=self._resolver,
            transport=self._transport,
        )
