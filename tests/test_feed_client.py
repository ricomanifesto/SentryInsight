import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
import os
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from src.services import fetch as fetch_module
from src.services.fetch import SentryDigestFeedClient
from src.services.public_fetch import PublicFetchStatusError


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
    pinned_utc = datetime(2026, 11, 15, 2, 30, tzinfo=timezone.utc)
    client = SentryDigestFeedClient(
        "https://example.com/feed.xml",
        now=lambda: pinned_utc,
    )
    client.client = FakeHttpClient()

    articles = asyncio.run(client.fetch_articles())

    assert articles == [
        {
            "title": "",
            "link": "",
            "summary": "",
            "published": "",
            "source": "Unknown Source",
            "date": "2026-11-15",
            "content": "",
        }
    ]


def test_fetch_articles_fallback_date_uses_utc_across_conflicting_timezones(
    monkeypatch,
):
    monkeypatch.setattr(
        fetch_module.feedparser,
        "parse",
        lambda _text, **_kwargs: SimpleNamespace(entries=[{}]),
    )
    # 02:30 UTC is still Nov 14 in UTC-10 and already Nov 15 in UTC+14.
    pinned_utc = datetime(2026, 11, 15, 2, 30, tzinfo=timezone.utc)
    observed_dates = []
    previous_tz = os.environ.get("TZ")
    try:
        for tz_name in ("Pacific/Honolulu", "Pacific/Kiritimati"):
            os.environ["TZ"] = tz_name
            if hasattr(time, "tzset"):
                time.tzset()
            client = SentryDigestFeedClient(
                "https://example.com/feed.xml",
                now=lambda: pinned_utc,
            )
            client.client = FakeHttpClient()
            articles = asyncio.run(client.fetch_articles())
            observed_dates.append(articles[0]["date"])
    finally:
        if previous_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous_tz
        if hasattr(time, "tzset"):
            time.tzset()
    assert observed_dates == ["2026-11-15", "2026-11-15"]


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


def _minimal_rss() -> str:
    return (
        "<rss version='2.0'><channel><title>Digest</title>"
        "<item><title>Advisory</title><link>https://example.test/a</link>"
        "<description>Summary</description></item></channel></rss>"
    )


def _minimal_bundle() -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "generated_at": "2026-11-15T12:00:00Z",
            "issue_date": "2026-11-15",
            "issue_url": "https://sentrydigest.ricomanifesto.com/archive/2026-11-15/",
            "items": [],
        }
    )


def _minimal_signals() -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "contract": "exploitation-signals",
            "contract_version": 1,
            "generated_at": "2026-11-15T12:00:00Z",
            "issue_date": "2026-11-15",
            "window_days": 14,
            "epistemic_disclosure": (
                "Signals fuse deterministic public catalogs with reporting velocity."
            ),
            "telemetry_providers": {
                "cisa_kev": {"status": "ok", "checked_at": "2026-11-15T12:00:00Z"},
                "enisa_euvd": {"status": "ok", "checked_at": "2026-11-15T12:00:00Z"},
                "first_epss": {"status": "ok", "checked_at": "2026-11-15T12:00:00Z"},
            },
            "signals": [],
        }
    )


@pytest.mark.parametrize("status_code", [429, 502, 503, 504])
def test_fetch_articles_retries_once_on_transient_http_status(status_code):
    attempts = 0
    sleeps: list[float] = []

    async def handler(_request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(status_code)
        return httpx.Response(200, text=_minimal_rss())

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    client = SentryDigestFeedClient(
        "https://example.test/feed.xml",
        transport=httpx.MockTransport(handler),
        sleep=fake_sleep,
        jitter=lambda base: base,
    )
    articles = asyncio.run(client.fetch_articles())

    assert len(articles) == 1
    assert attempts == 2
    assert sleeps == [fetch_module.FEED_RETRY_BASE_DELAY_SECONDS]


def test_fetch_articles_retries_once_on_connection_reset_and_sidecars_retry():
    calls = {"bundle": 0, "signals": 0}
    sleeps: list[float] = []

    async def handler(request):
        if request.url.path == "/bundle.json":
            calls["bundle"] += 1
            if calls["bundle"] == 1:
                raise httpx.ReadError("connection reset by peer")
            return httpx.Response(200, text=_minimal_bundle())
        if request.url.path == "/signals.json":
            calls["signals"] += 1
            if calls["signals"] == 1:
                return httpx.Response(503, headers={"Retry-After": "2"})
            return httpx.Response(200, text=_minimal_signals())
        return httpx.Response(200, text=_minimal_rss())

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    client = SentryDigestFeedClient(
        "https://example.test/feed.xml",
        digest_bundle_url="https://example.test/bundle.json",
        cve_signals_url="https://example.test/signals.json",
        transport=httpx.MockTransport(handler),
        sleep=fake_sleep,
        jitter=lambda base: base,
    )
    bundle = asyncio.run(client.fetch_digest_bundle())
    signals = asyncio.run(client.fetch_exploitation_signals())

    assert bundle is not None
    assert signals is not None
    assert calls == {"bundle": 2, "signals": 2}
    assert sleeps == [fetch_module.FEED_RETRY_BASE_DELAY_SECONDS, 2.0]


def test_fetch_retry_honors_http_date_retry_after_and_fails_fast_when_over_budget():
    pinned_now = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)
    retry_date = format_datetime(pinned_now + timedelta(seconds=3), usegmt=True)
    sleeps: list[float] = []
    attempts = 0

    async def handler(_request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": retry_date})
        return httpx.Response(200, text=_minimal_rss())

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    client = SentryDigestFeedClient(
        "https://example.test/feed.xml",
        transport=httpx.MockTransport(handler),
        now=lambda: pinned_now,
        sleep=fake_sleep,
        jitter=lambda base: base,
    )
    articles = asyncio.run(client.fetch_articles())
    assert len(articles) == 1
    assert attempts == 2
    assert sleeps == [3.0]

    # Retry-After exceeding remaining budget fails fast in 1 attempt with zero sleeps.
    over_budget_attempts = 0
    over_budget_sleeps: list[float] = []

    async def over_budget_handler(_request):
        nonlocal over_budget_attempts
        over_budget_attempts += 1
        return httpx.Response(429, headers={"Retry-After": "120"})

    async def record_sleep(delay: float) -> None:
        over_budget_sleeps.append(delay)

    failing_client = SentryDigestFeedClient(
        "https://example.test/feed.xml",
        transport=httpx.MockTransport(over_budget_handler),
        now=lambda: pinned_now,
        sleep=record_sleep,
        jitter=lambda base: base,
    )
    with pytest.raises(PublicFetchStatusError, match="Unexpected HTTP status 429"):
        asyncio.run(failing_client.fetch_articles())
    assert over_budget_attempts == 1
    assert over_budget_sleeps == []


@pytest.mark.parametrize("status_code", [400, 401, 403, 404])
def test_fetch_articles_does_not_retry_deterministic_4xx(status_code):
    attempts = 0
    sleeps: list[float] = []

    async def handler(_request):
        nonlocal attempts
        attempts += 1
        return httpx.Response(status_code)

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    client = SentryDigestFeedClient(
        "https://example.test/feed.xml",
        transport=httpx.MockTransport(handler),
        sleep=fake_sleep,
    )
    with pytest.raises(PublicFetchStatusError):
        asyncio.run(client.fetch_articles())
    assert attempts == 1
    assert sleeps == []


@pytest.mark.wall_clock
def test_enrichment_per_host_bulkhead_prevents_slow_host_from_starving_healthy_host(
    monkeypatch,
):
    slow_release = asyncio.Event()
    slow_in_flight = 0
    slow_peak = 0
    healthy_finished_while_slow_blocked = 0

    async def fake_fetch(link, **_kwargs):
        nonlocal slow_in_flight, slow_peak, healthy_finished_while_slow_blocked
        if "slow.example.test" in link:
            slow_in_flight += 1
            slow_peak = max(slow_peak, slow_in_flight)
            try:
                await slow_release.wait()
            finally:
                slow_in_flight -= 1
            return "<article><p>Slow body</p></article>", False
        if not slow_release.is_set():
            healthy_finished_while_slow_blocked += 1
            if healthy_finished_while_slow_blocked == 2:
                slow_release.set()
        return "<article><p>Healthy body</p></article>", False

    monkeypatch.setattr(fetch_module, "fetch_public_text", fake_fetch)
    articles = [
        {
            "title": f"Slow {i}",
            "link": f"https://slow.example.test/{i}",
            "content": f"Slow feed {i}",
        }
        for i in range(6)
    ] + [
        {
            "title": f"Healthy {i}",
            "link": f"https://healthy.example.test/{i}",
            "content": f"Healthy feed {i}",
        }
        for i in range(2)
    ]

    client = SentryDigestFeedClient("https://example.test/feed.xml")
    result = asyncio.run(
        asyncio.wait_for(client.enrich_article_content(articles), timeout=2.0)
    )

    assert healthy_finished_while_slow_blocked == 2
    assert slow_peak <= fetch_module.ARTICLE_HOST_CONCURRENCY
    assert [a["content_kind"] for a in result] == ["article"] * 8


def test_enrichment_per_host_circuit_breaker_trips_on_429_and_consecutive_failures(
    monkeypatch,
):
    for mode in ("429", "503"):
        calls = {"broken": 0, "healthy": 0}

        async def fake_fetch(link, **_kwargs):
            if "broken.example.test" in link:
                calls["broken"] += 1
                if mode == "429":
                    raise PublicFetchStatusError(429, retry_after="60")
                raise PublicFetchStatusError(503)
            calls["healthy"] += 1
            return "<article><p>Healthy body</p></article>", False

        monkeypatch.setattr(fetch_module, "fetch_public_text", fake_fetch)
        articles = [
            {
                "title": f"Broken {i}",
                "link": f"https://broken.example.test/{i}",
                "content": f"Fallback {i}",
            }
            for i in range(6)
        ] + [
            {
                "title": "Healthy 0",
                "link": "https://healthy.example.test/0",
                "content": "Healthy fallback",
            }
        ]

        client = SentryDigestFeedClient("https://example.test/feed.xml")
        result = asyncio.run(client.enrich_article_content(articles))

        assert calls["healthy"] == 1
        assert calls["broken"] <= fetch_module.ARTICLE_HOST_CONCURRENCY + 1
        assert calls["broken"] < 6
        assert [a["content_kind"] for a in result] == ["feed"] * 6 + ["article"]
        assert result[0]["content"] == "Fallback 0"
        assert result[-1]["content"] == "Healthy body"


@pytest.mark.wall_clock
def test_enrichment_overall_deadline_cancels_stalled_tasks_and_keeps_fallbacks(
    monkeypatch,
):
    monkeypatch.setattr(fetch_module, "ENRICHMENT_TIMEOUT_SECONDS", 0.3)
    cancelled = 0
    in_flight = 0

    async def fake_fetch(link, **_kwargs):
        nonlocal cancelled, in_flight
        if "fast.example.test" in link:
            return "<article><p>Fast body</p></article>", False
        in_flight += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled += 1
            raise
        finally:
            in_flight -= 1
        return "", False

    monkeypatch.setattr(fetch_module, "fetch_public_text", fake_fetch)
    articles = [
        {
            "title": f"Fast {i}",
            "link": f"https://fast.example.test/{i}",
            "content": f"Fast feed {i}",
        }
        for i in range(2)
    ] + [
        {
            "title": f"Stalled {i}",
            "link": f"https://stalled-{i}.example.test/article",
            "content": f"Stalled feed {i}",
        }
        for i in range(4)
    ]

    client = SentryDigestFeedClient("https://example.test/feed.xml")
    result = asyncio.run(
        asyncio.wait_for(client.enrich_article_content(articles), timeout=1.5)
    )

    assert cancelled == 4
    assert in_flight == 0
    assert [(a["content"], a["content_kind"]) for a in result] == [
        ("Fast body", "article"),
        ("Fast body", "article"),
        ("Stalled feed 0", "feed"),
        ("Stalled feed 1", "feed"),
        ("Stalled feed 2", "feed"),
        ("Stalled feed 3", "feed"),
    ]
