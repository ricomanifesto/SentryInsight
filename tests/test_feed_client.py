import asyncio
import threading
from types import SimpleNamespace

from src.services import fetch as fetch_module
from src.services.fetch import SentryDigestFeedClient


class FakeResponse:
    text = "<rss><channel><item /></channel></rss>"

    def raise_for_status(self):
        pass


class FakeHttpClient:
    async def get(self, _url):
        return FakeResponse()


class TrackingArticleClient:
    called = False

    def __init__(self, *_args, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, _url):
        type(self).called = True
        raise AssertionError("missing article links should not be fetched")


class TrackingFeedClient:
    exit_calls = 0
    should_fail = False

    def __init__(self, *_args, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        type(self).exit_calls += 1

    async def get(self, _url):
        if type(self).should_fail:
            raise RuntimeError("feed unavailable")
        return FakeResponse()


def test_fetch_articles_preserves_safe_defaults_for_sparse_feed_entries(monkeypatch):
    monkeypatch.setattr(
        fetch_module.feedparser,
        "parse",
        lambda _text, **_kwargs: SimpleNamespace(entries=[{}]),
    )
    client = SentryDigestFeedClient("https://example.com/feed.xml")
    client.client = FakeHttpClient()

    articles = asyncio.run(client.fetch_articles())

    assert articles == [
        {
            "title": "",
            "link": "",
            "summary": "",
            "published": "",
            "source": "Unknown Source",
            "date": articles[0]["date"],
            "content": "",
        }
    ]


def test_enrich_article_content_skips_full_fetch_when_link_is_missing(monkeypatch):
    TrackingArticleClient.called = False
    monkeypatch.setattr(fetch_module.httpx, "AsyncClient", TrackingArticleClient)
    client = SentryDigestFeedClient("https://example.com/feed.xml")

    articles = asyncio.run(
        client.enrich_article_content(
            [
                {
                    "title": "Sparse article",
                    "summary": "Summary only",
                    "link": "",
                    "content": "",
                }
            ]
        )
    )

    assert articles[0]["content"] == "# Sparse article\nSummary only\n"
    assert TrackingArticleClient.called is False


def test_default_feed_client_closes_after_success(monkeypatch):
    TrackingFeedClient.exit_calls = 0
    TrackingFeedClient.should_fail = False
    monkeypatch.setattr(fetch_module.httpx, "AsyncClient", TrackingFeedClient)
    monkeypatch.setattr(
        fetch_module.feedparser,
        "parse",
        lambda _text, **_kwargs: SimpleNamespace(entries=[]),
    )

    articles = asyncio.run(
        SentryDigestFeedClient("https://example.com/feed.xml").fetch_articles()
    )

    assert articles == []
    assert TrackingFeedClient.exit_calls == 1


def test_default_feed_client_closes_after_failure(monkeypatch):
    TrackingFeedClient.exit_calls = 0
    TrackingFeedClient.should_fail = True
    monkeypatch.setattr(fetch_module.httpx, "AsyncClient", TrackingFeedClient)

    try:
        asyncio.run(
            SentryDigestFeedClient("https://example.com/feed.xml").fetch_articles()
        )
    except RuntimeError as error:
        assert str(error) == "feed unavailable"
    else:
        raise AssertionError("fetch_articles should propagate the transport failure")

    assert TrackingFeedClient.exit_calls == 1


def test_enrichment_fetches_concurrently_over_one_client_and_keeps_order(monkeypatch):
    class ConcurrentArticleClient:
        instances = 0
        in_flight = 0
        peak = 0

        def __init__(self, *_args, **_kwargs):
            type(self).instances += 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url):
            cls = type(self)
            cls.in_flight += 1
            cls.peak = max(cls.peak, cls.in_flight)
            index = int(url.rsplit("/", 1)[-1])
            # Later articles answer first; results must still follow input order.
            await asyncio.sleep(0.001 * (20 - index))
            cls.in_flight -= 1
            return SimpleNamespace(
                status_code=200,
                text=f"<article><p>Body {index}</p></article>",
            )

    monkeypatch.setattr(fetch_module.httpx, "AsyncClient", ConcurrentArticleClient)
    articles = [
        {"title": f"Story {i}", "link": f"https://example.com/{i}", "content": ""}
        for i in range(20)
    ]

    result = asyncio.run(
        SentryDigestFeedClient("https://example.com/feed.xml").enrich_article_content(
            articles
        )
    )

    assert [article["content"] for article in result] == [
        f"Body {i}" for i in range(20)
    ]
    assert all(article["content_kind"] == "article" for article in result)
    assert ConcurrentArticleClient.instances == 1
    assert 1 < ConcurrentArticleClient.peak <= fetch_module.ARTICLE_FETCH_CONCURRENCY


def test_enrichment_preserves_order_and_each_failed_articles_feed(monkeypatch):
    count = fetch_module.ARTICLE_FETCH_CONCURRENCY + 3
    articles = [
        {
            "title": f"Story {i}",
            "link": f"https://example.test/{i}",
            "content": f"Feed {i}",
        }
        for i in range(count)
    ]

    async def enrich(failures):
        async def fetch(link, **kwargs):
            i = int(link.rsplit("/", 1)[-1])
            if i in failures:
                raise TimeoutError
            return f"<article><p>Body {i}</p></article>", False

        monkeypatch.setattr(fetch_module, "fetch_public_text", fetch)
        client = SentryDigestFeedClient("https://example.test/feed.xml")
        return await client.enrich_article_content([a.copy() for a in articles])

    for failures in ({1}, set(range(count))):
        result = asyncio.run(enrich(failures))
        assert [(a["link"], a["content"], a["content_kind"]) for a in result] == [
            (
                (a["link"], f"Feed {i}", "feed")
                if i in failures
                else (a["link"], f"Body {i}", "article")
            )
            for i, a in enumerate(articles)
        ]


def test_enrichment_offloads_article_extraction_off_event_loop_and_overlaps(
    monkeypatch,
):
    real_extract = fetch_module.extract_article_content
    barrier = threading.Barrier(2, timeout=2.0)
    thread_ids: list[int] = []
    loop_thread_box: list[int] = []
    lock = threading.Lock()
    active = 0
    peak_active = 0

    class FastArticleClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url):
            index = int(url.rsplit("/", 1)[-1])
            return SimpleNamespace(
                status_code=200,
                text=(
                    f"<article><p>Body {index}</p>"
                    f'<a href="https://vendor.example/{index}">Advisory</a></article>'
                ),
            )

    def tracked_extract(markup: str, url: str):
        nonlocal active, peak_active
        current_thread = threading.get_ident()
        assert loop_thread_box, "event loop thread id should be recorded"
        assert (
            current_thread != loop_thread_box[0]
        ), "extract_article_content must run off the asyncio event-loop thread"
        with lock:
            thread_ids.append(current_thread)
            active += 1
            peak_active = max(peak_active, active)
        try:
            barrier.wait()
            return real_extract(markup, url)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(fetch_module.httpx, "AsyncClient", FastArticleClient)
    monkeypatch.setattr(fetch_module, "extract_article_content", tracked_extract)

    articles = [
        {"title": f"Story {i}", "link": f"https://example.com/{i}", "content": ""}
        for i in range(4)
    ]

    async def run():
        loop_thread_box.append(threading.get_ident())
        client = SentryDigestFeedClient("https://example.com/feed.xml")
        return await client.enrich_article_content(articles)

    result = asyncio.run(run())

    assert [article["content"] for article in result] == [
        f"Body {i}\n\nAdvisory" for i in range(4)
    ]
    assert [article["source_links"] for article in result] == [
        [f"https://vendor.example/{i}"] for i in range(4)
    ]
    assert all(article["content_kind"] == "article" for article in result)
    assert len(thread_ids) == 4
    assert all(tid != loop_thread_box[0] for tid in thread_ids)
    assert peak_active >= 2
