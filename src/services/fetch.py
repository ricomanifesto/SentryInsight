import asyncio
import logging
from typing import List, Dict, Any
import httpx
import feedparser

from .article_content import extract_article_content, normalize_feed_content
from datetime import datetime

from ..core.article_policy import (
    exclude_virtual_event_promotions,
    is_virtual_event_promotion,
)

logger = logging.getLogger(__name__)

# Article pages come from a few publisher hosts; stay browser-polite.
ARTICLE_FETCH_CONCURRENCY = 6


class SentryDigestFeedClient:
    """
    Client for fetching articles from the SentryDigest RSS feed.
    """

    def __init__(self, feed_url: str):
        """
        Initialize the fetcher with the feed URL

        Args:
            feed_url: URL of the SentryDigest RSS feed
        """
        self.feed_url = feed_url
        self.client = None

    async def _fetch_articles_with_client(
        self, client: httpx.AsyncClient
    ) -> List[Dict[str, Any]]:
        response = await client.get(self.feed_url)
        response.raise_for_status()

        feed = await asyncio.to_thread(feedparser.parse, response.text)
        # Inspect original text before feedparser's HTML rewriting can lose
        # HTML5 entities. Only the normal sanitized parse supplies retained data.
        original_feed = await asyncio.to_thread(
            feedparser.parse,
            response.text,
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
            else:
                async with httpx.AsyncClient(
                    follow_redirects=True, timeout=30.0
                ) as client:
                    articles = await self._fetch_articles_with_client(client)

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
        ``ARTICLE_FETCH_CONCURRENCY``) over one pooled client; results keep the
        input order and each article keeps its own feed-content fallback.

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
            timeout = httpx.Timeout(10.0, connect=5.0)
            async with httpx.AsyncClient(
                timeout=timeout, follow_redirects=True
            ) as client:
                kept = await asyncio.gather(
                    *(
                        self._fetch_article(client, semaphore, article, fallback)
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
