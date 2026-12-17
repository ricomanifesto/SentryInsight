"""Conformance tests for the shared portfolio primitives contract."""

from __future__ import annotations

import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading

import httpx
import pytest

from scripts.build_static_artifact import StaticArtifactError, check_public_path
from src.core.article_policy import is_virtual_event_promotion
from src.core.public_site import SITES, emitted_origin

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = REPO_ROOT / "contracts" / "portfolio-primitives-v3.json"
VERIFIER_PATH = REPO_ROOT / "contracts" / "portfolio_primitives_verifier_v3.py"
CONTRACT_SHA256 = "d41487de26edf54712dddf1575e03cf65fb28c267b929c9c84c888ae35ed7947"
VERIFIER_SHA256 = "79dd8205da683d40a519032fa943cac68fa3689a5f3c6e79c2e2f9b3fe7ba805"
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


# 1. Public artifact boundary


@pytest.mark.parametrize(
    "case",
    CONTRACT["public_artifact_boundary"]["path_cases"],
    ids=lambda c: f"{c['category']}:{c['path']}",
)
def test_public_artifact_boundary_path_cases(case):
    if case["allowed"]:
        check_public_path(case["path"])
    else:
        with pytest.raises(StaticArtifactError):
            check_public_path(case["path"])


@pytest.mark.parametrize(
    "case",
    CONTRACT["public_artifact_boundary"]["content_marker_cases"],
    ids=lambda c: c["id"],
)
def test_public_artifact_boundary_content_marker_cases(case):
    assert is_virtual_event_promotion({"title": case["input"]}) is case["excluded"]


# 2. Public fetch policy


@pytest.mark.parametrize(
    "case",
    CONTRACT["public_fetch_policy"]["ip_cases"],
    ids=lambda c: f"{c['category']}:{c['ip']}",
)
def test_public_fetch_policy_ip_cases(case):
    from src.services.public_fetch import _public_address, is_public_unicast_ip

    assert is_public_unicast_ip(case["ip"]) is case["public_unicast"]
    if case["public_unicast"]:
        assert _public_address(case["ip"])
    else:
        with pytest.raises(ValueError):
            _public_address(case["ip"])


def test_public_fetch_policy_rejects_scoped_ipv6_zone_id():
    from src.services.public_fetch import is_public_unicast_ip

    assert is_public_unicast_ip("fe80::1%eth0") is False
    assert is_public_unicast_ip("2606:4700:4700::1111%en0") is False


@pytest.mark.parametrize(
    "case",
    CONTRACT["public_fetch_policy"]["url_cases"],
    ids=lambda c: c["url"],
)
def test_public_fetch_policy_url_cases(case):
    from src.services.public_fetch import validate_public_url

    if case["allowed_shape"]:
        parsed = validate_public_url(case["url"])
        assert isinstance(parsed, httpx.URL)
    else:
        with pytest.raises(ValueError):
            validate_public_url(case["url"])


def test_public_fetch_rejects_mixed_public_and_private_dns_answers():
    from src.services.public_fetch import resolve_public_destination

    async def mixed_resolver(_host: str, _port: int):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443)),
        ]

    with pytest.raises(ValueError):
        asyncio.run(
            resolve_public_destination(
                httpx.URL("https://example.com/feed.xml"),
                resolver=mixed_resolver,
            )
        )


def test_public_fetch_prefers_ipv4_when_all_answers_are_public():
    from src.services.public_fetch import resolve_public_destination

    async def dual_stack_resolver(_host: str, _port: int):
        return [
            (
                socket.AF_INET6,
                socket.SOCK_STREAM,
                6,
                "",
                ("2606:4700:4700::1111", 443, 0, 0),
            ),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443)),
        ]

    address = asyncio.run(
        resolve_public_destination(
            httpx.URL("https://example.com/feed.xml"),
            resolver=dual_stack_resolver,
        )
    )
    assert address == "1.1.1.1"


def test_public_fetch_rejects_redirect_to_loopback():
    from src.services.public_fetch import fetch_public_text

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "example.com":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret"})
        return httpx.Response(200, text="should never reach loopback")

    with pytest.raises(ValueError):
        asyncio.run(
            fetch_public_text(
                "https://example.com/feed.xml",
                max_bytes=1024,
                timeout=5.0,
                transport=httpx.MockTransport(handler),
            )
        )

    assert seen == ["https://example.com/feed.xml"]


def test_public_fetch_detects_truncation_at_max_bytes_plus_one():
    from src.services.public_fetch import fetch_public_text

    def exact_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"a" * 16)

    def oversized_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"a" * 17)

    exact_text, exact_truncated = asyncio.run(
        fetch_public_text(
            "https://example.com/exact",
            max_bytes=16,
            timeout=5.0,
            transport=httpx.MockTransport(exact_handler),
        )
    )
    assert exact_text == "a" * 16
    assert exact_truncated is False

    over_text, over_truncated = asyncio.run(
        fetch_public_text(
            "https://example.com/over",
            max_bytes=16,
            timeout=5.0,
            transport=httpx.MockTransport(oversized_handler),
        )
    )
    assert over_text == "a" * 16
    assert over_truncated is True


def test_public_fetch_pins_ip_sets_host_and_sni_and_disables_ambient_proxy(monkeypatch):
    from src.services import public_fetch

    recorded: list[dict] = []

    class FakeStreamResponse:
        status_code = 200
        headers: dict[str, str] = {}
        charset_encoding = "utf-8"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def aiter_bytes(self):
            yield b"ok"

    class InspectingClient:
        def __init__(self, **kwargs):
            recorded.append({"client_kwargs": kwargs})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, method, url, *, headers=None, extensions=None):
            recorded[-1].update(
                method=method,
                url=url,
                headers=headers,
                extensions=extensions,
            )
            return FakeStreamResponse()

    async def ipv6_only_resolver(_host: str, _port: int):
        return [
            (
                socket.AF_INET6,
                socket.SOCK_STREAM,
                6,
                "",
                ("2606:4700:4700::1111", 443, 0, 0),
            )
        ]

    monkeypatch.setattr(public_fetch.httpx, "AsyncClient", InspectingClient)

    text, truncated = asyncio.run(
        public_fetch.fetch_public_text(
            "https://example.com/feed.xml#frag",
            max_bytes=64,
            timeout=5.0,
            resolver=ipv6_only_resolver,
        )
    )
    assert text == "ok"
    assert truncated is False
    assert len(recorded) == 1
    entry = recorded[0]
    assert entry["client_kwargs"]["follow_redirects"] is False
    assert entry["client_kwargs"]["trust_env"] is False
    assert str(entry["url"]) == "https://[2606:4700:4700::1111]/feed.xml"
    assert entry["headers"] == {"Host": "example.com"}
    assert entry["extensions"] == {"sni_hostname": "example.com"}


def test_feed_client_rejects_private_and_loopback_urls_when_unmanaged():
    from src.services.fetch import SentryDigestFeedClient

    for blocked in (
        "http://127.0.0.1/feed.xml",
        "https://10.0.0.1/feed.xml",
        "http://169.254.169.254/latest/meta-data/",
        "https://[::1]/feed.xml",
        "https://user:pass@example.com/feed.xml",
        "https://example.com:8443/feed.xml",
    ):
        with pytest.raises(ValueError):
            asyncio.run(SentryDigestFeedClient(blocked).fetch_articles())


def test_feed_client_refuses_truncated_rss_feed(monkeypatch):
    from src.services import fetch as fetch_module

    async def truncated_fetch(*_args, **_kwargs):
        return "<rss><channel><item><title>Partial", True

    monkeypatch.setattr(fetch_module, "fetch_public_text", truncated_fetch)

    with pytest.raises(ValueError, match="truncated|size"):
        asyncio.run(
            fetch_module.SentryDigestFeedClient(
                "https://example.com/feed.xml"
            ).fetch_articles()
        )


# 3. JEV decision protocol


def test_jev_gateway_constants_match_contract():
    from src.core import jev_gateway

    spec = CONTRACT["jev_decision_protocol"]
    assert jev_gateway.MODEL == spec["model"]
    assert jev_gateway.MODEL_PATTERN.pattern == spec["model_pattern"]
    assert jev_gateway.ENDPOINT == spec["endpoint"]
    assert jev_gateway.MAX_ARTICLES == spec["max_articles"]
    assert jev_gateway.MAX_BATCH_ARTICLES == spec["max_batch_articles"]
    assert jev_gateway.MAX_REQUEST_BYTES == spec["max_request_bytes"]
    assert jev_gateway.MAX_RESPONSE_BYTES == spec["max_response_bytes"]
    assert jev_gateway.MAX_IN_FLIGHT == spec["max_in_flight"]
    assert jev_gateway.PROBABILITY_SUM_TOLERANCE == spec["probability_sum_tolerance"]
    assert jev_gateway.DECISION_ERROR_CODES == frozenset(spec["error_codes"])


@pytest.mark.parametrize(
    "case",
    CONTRACT["jev_decision_protocol"]["response_cases"],
    ids=lambda c: c["id"],
)
def test_jev_decision_protocol_response_cases(case):
    from src.core import exploitation_decisions as decisions
    from src.core import jev_gateway

    raw = case["raw_json"].encode("utf-8")
    indices = tuple(case["indices"])
    labels = tuple(case["labels"])

    if case["expect_valid"]:
        gateway_result = jev_gateway.parse_decision_batch(raw, indices, labels=labels)
        assert gateway_result.input_tokens == case["expected_input_tokens"]
        assert gateway_result.cost == case["expected_cost"]
        assert len(gateway_result.decisions) == len(indices)

        domain_result = decisions.parse_decisions(raw, indices, labels=labels)
        assert domain_result.input_tokens == case["expected_input_tokens"]
        assert domain_result.cost == case["expected_cost"]
    else:
        with pytest.raises(jev_gateway.DecisionError) as gateway_err:
            jev_gateway.parse_decision_batch(raw, indices, labels=labels)
        assert gateway_err.value.code == case["expected_error_code"]

        with pytest.raises(decisions.DecisionError) as domain_err:
            decisions.parse_decisions(raw, indices, labels=labels)
        assert domain_err.value.code == case["expected_error_code"]


def test_jev_article_decision_usable_semantics():
    from src.core.jev_gateway import ArticleDecision

    relevant = ArticleDecision(
        0,
        "relevant",
        {"relevant": 0.96, "irrelevant": 0.03, "insufficient_evidence": 0.01},
        0.96,
    )
    uncertain = ArticleDecision(
        1,
        "relevant",
        {"relevant": 0.80, "irrelevant": 0.15, "insufficient_evidence": 0.05},
        0.80,
    )
    insufficient = ArticleDecision(
        2,
        "insufficient_evidence",
        {"relevant": 0.01, "irrelevant": 0.01, "insufficient_evidence": 0.98},
        0.98,
    )

    assert relevant.probability == pytest.approx(0.96)
    assert relevant.usable(0.95) is True
    assert uncertain.usable(0.95) is False
    assert insufficient.usable(0.50) is False


def test_jev_gateway_cancels_in_flight_sibling_tasks_on_batch_error():
    from src.core import jev_gateway

    sibling_started = asyncio.Event()
    sibling_cancelled = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if "article_0" in payload["questions"]:
            await sibling_started.wait()
            return httpx.Response(500)
        sibling_started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            sibling_cancelled.set()
            raise
        return httpx.Response(200)

    batches = [
        (
            json.dumps(
                {
                    "model": jev_gateway.MODEL,
                    "state": {"article_0": {"title": "A"}},
                    "questions": {"article_0": {"type": "choice"}},
                }
            ).encode("utf-8"),
            (0,),
        ),
        (
            json.dumps(
                {
                    "model": jev_gateway.MODEL,
                    "state": {"article_1": {"title": "B"}},
                    "questions": {"article_1": {"type": "choice"}},
                }
            ).encode("utf-8"),
            (1,),
        ),
    ]

    async def scenario():
        with pytest.raises(jev_gateway.DecisionError) as error:
            await jev_gateway.execute_decision_batches(
                batches,
                api_key="test-key",
                labels=("relevant", "irrelevant", "insufficient_evidence"),
                timeout=5.0,
                transport=httpx.MockTransport(handler),
            )
        assert error.value.code == "http_error"
        assert sibling_cancelled.is_set()

    asyncio.run(scenario())


def test_jev_gateway_enforces_caller_deadline():
    import time
    from src.core import jev_gateway

    batches = [
        (
            json.dumps(
                {
                    "model": jev_gateway.MODEL,
                    "state": {"article_0": {"title": "A"}},
                    "questions": {"article_0": {"type": "choice"}},
                }
            ).encode("utf-8"),
            (0,),
        )
    ]

    with pytest.raises(jev_gateway.DecisionError) as error:
        asyncio.run(
            jev_gateway.execute_decision_batches(
                batches,
                api_key="test-key",
                labels=("relevant", "irrelevant", "insufficient_evidence"),
                timeout=5.0,
                deadline=time.monotonic() - 1.0,
                transport=httpx.MockTransport(
                    lambda _request: (_ for _ in ()).throw(
                        AssertionError("expired deadline must not send")
                    )
                ),
            )
        )
    assert error.value.code == "deadline"


# 4. Model route provenance & public_site interface


@pytest.mark.parametrize(
    "case",
    CONTRACT["model_route_provenance"]["cases"],
    ids=lambda c: c["id"],
)
def test_model_route_provenance_contract_cases(case):
    from src.core.model_route_provenance import (
        ModelRouteAttemptObservation,
        ModelRouteAttemptOutcome,
        ModelRouteProvenance,
    )

    attempts = [
        ModelRouteAttemptObservation(
            requested_model=item["requested_model"],
            selected_model=item["selected_model"],
            actual_model=item["actual_model"],
            provider=item["provider"],
            outcome=ModelRouteAttemptOutcome(item["outcome"]),
            error_code=item["error_code"],
            retryable=item["retryable"],
        )
        for item in case["attempts"]
    ]

    provenance = ModelRouteProvenance.summarize(
        requested_models=case["requested_models"],
        requested_providers=case["requested_providers"],
        attempts=attempts,
    )
    payload = provenance.to_dict()

    for field in CONTRACT["model_route_provenance"]["required_fields"]:
        assert field in payload

    expected = case["expected"]
    assert payload["selected_models"] == expected["selected_models"]
    assert payload["actual_models"] == expected["actual_models"]
    assert payload["providers"] == expected["providers"]
    assert payload["used_fallback"] is expected["used_fallback"]
    assert payload["request_count"] == expected["request_count"]
    assert len(payload["attempts"]) == expected["attempts_count"]

    if expected["request_count"] == 0:
        assert provenance.generation_fallback_state() == "unavailable"
    elif expected["used_fallback"]:
        assert provenance.generation_fallback_state() == "fallback"
    else:
        assert provenance.generation_fallback_state() == "primary"


def test_openrouter_client_exposes_route_observation_helper():
    from src.core.model_route_provenance import (
        ModelRouteObservation,
        ModelRouteProvenance,
        ModelRoutePurpose,
    )
    from src.core.opencode_client import parse_model_selection
    from src.core.openrouter_client import OpenRouterClient

    model_id = "nvidia/nemotron-3-ultra-550b-a55b:free"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": model_id,
                "choices": [
                    {"finish_reason": "stop", "message": {"content": "Report"}}
                ],
            },
        )

    client = OpenRouterClient(
        api_key="test-key",
        transport=httpx.MockTransport(handler),
    )
    assert client.last_route_observation() is None

    text = asyncio.run(
        client.generate(
            system_prompt="sys",
            user_prompt="user",
            model=parse_model_selection(f"openrouter/{model_id}"),
        )
    )
    assert text == "Report"
    observation = client.last_route_observation()
    assert isinstance(observation, ModelRouteObservation)
    assert observation.requested_model == model_id
    assert observation.selected_model == model_id
    assert observation.actual_model == model_id
    assert observation.purpose == ModelRoutePurpose.GENERATION

    summary = ModelRouteProvenance.summarize(
        requested_models=[model_id],
        requested_providers=["OpenRouter"],
        attempts=[observation],
    )
    assert summary.used_fallback is False
    assert summary.request_count == 1


def test_public_site_presentation_origins():
    from src.core.public_site import presentation_origins

    origins = presentation_origins()
    assert set(origins) == set(SITES)
    for site in SITES:
        assert origins[site] == emitted_origin(site)


# 5. Epistemic surface contracts for SentryInsight


def test_epistemic_surface_contracts_sentryinsight_index_html():
    expected_contracts = CONTRACT["epistemic_surface_contracts"]["SentryInsight"]
    assert expected_contracts == [
        "Insight.SummaryFirst.v1",
        "Insight.FindingDisclosure.v1",
        "Insight.SourceReportingLinks.v1",
        "Insight.ClosingProvenance.v1",
    ]

    html = (REPO_ROOT / "index.html").read_text(encoding="utf-8")

    # Insight.SummaryFirst.v1 & Insight.ClosingProvenance.v1
    summary_pos = html.index('id="executive-summary"')
    about_pos = html.index('id="about-this-report"')
    assert summary_pos < about_pos

    # Insight.FindingDisclosure.v1
    assert "<details" in html
    assert 'class="finding-disclosure"' in html
    assert re.search(r'aria-controls="[^"]+-details"', html)

    # Insight.SourceReportingLinks.v1
    assert re.search(r'href="https://[^"]+#reporting-[0-9a-f]+"', html)

    # Closing provenance metadata payload
    match = re.search(
        r'<script id="report-metadata" type="application/json">(.*?)</script>',
        html,
        re.S,
    )
    assert match is not None
    metadata = json.loads(match.group(1))
    assert metadata["digest_issue_url"].startswith("https://")
    assert metadata["generated_at"]
    assert metadata["findings"]


# 6. Portfolio primitives verifier CLI


def test_portfolio_primitives_verifier_cli_fetch_compare_and_kit(tmp_path):
    contract_bytes = CONTRACT_PATH.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/contract.json":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(contract_bytes)))
                self.end_headers()
                self.wfile.write(contract_bytes)
                return
            self.send_response(503)
            self.end_headers()

        def log_message(self, _format, *_args):
            return None

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        loopback_available = True
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                pass
        except PermissionError:
            loopback_available = False

        fetched = tmp_path / "canonical.json"
        canonical_url = (
            f"http://127.0.0.1:{port}/contract.json"
            if loopback_available
            else CONTRACT_PATH.resolve().as_uri()
        )
        fetch_ok = subprocess.run(
            [
                sys.executable,
                str(VERIFIER_PATH),
                "fetch",
                "--artifact",
                "contract",
                "--canonical-url",
                canonical_url,
                "--canonical-output",
                str(fetched),
                "--attempts",
                "1",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert fetch_ok.returncode == 0, fetch_ok.stderr
        assert fetched.read_bytes() == contract_bytes

        unavailable_url = (
            f"http://127.0.0.1:{port}/missing.json"
            if loopback_available
            else "http://127.0.0.1:9/unavailable"
        )
        fetch_unavailable = subprocess.run(
            [
                sys.executable,
                str(VERIFIER_PATH),
                "fetch",
                "--artifact",
                "contract",
                "--canonical-url",
                unavailable_url,
                "--canonical-output",
                str(tmp_path / "unavailable.json"),
                "--attempts",
                "1",
                "--timeout-seconds",
                "0.5",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert fetch_unavailable.returncode == 2
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    compare_match = subprocess.run(
        [
            sys.executable,
            str(VERIFIER_PATH),
            "compare",
            "--artifact",
            "contract",
            "--local-artifact",
            str(CONTRACT_PATH),
            "--canonical-artifact",
            str(fetched),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert compare_match.returncode == 0, compare_match.stderr

    compare_unavailable = subprocess.run(
        [
            sys.executable,
            str(VERIFIER_PATH),
            "compare",
            "--artifact",
            "contract",
            "--local-artifact",
            str(CONTRACT_PATH),
            "--canonical-artifact",
            str(tmp_path / "does-not-exist.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert compare_unavailable.returncode == 2

    drifted = tmp_path / "drifted.json"
    drifted.write_text('{"drifted": true}\n', encoding="utf-8")
    compare_drift = subprocess.run(
        [
            sys.executable,
            str(VERIFIER_PATH),
            "compare",
            "--artifact",
            "contract",
            "--local-artifact",
            str(drifted),
            "--canonical-artifact",
            str(fetched),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert compare_drift.returncode == 3

    kit_check = subprocess.run(
        [
            sys.executable,
            str(VERIFIER_PATH),
            "verify-publication-kit",
            "--repo-root",
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert kit_check.returncode == 0, kit_check.stderr


# 7. Pinned digests and resilient multi-origin fetch fallback


def test_portfolio_primitives_artifacts_match_pinned_digests():
    from scripts.fetch_portfolio_primitives import (
        DEFAULT_VERIFIER,
        PINNED_ARTIFACTS,
        SECONDARY_CANONICAL_URLS,
    )

    assert hashlib.sha256(CONTRACT_PATH.read_bytes()).hexdigest() == CONTRACT_SHA256
    assert hashlib.sha256(VERIFIER_PATH.read_bytes()).hexdigest() == VERIFIER_SHA256
    assert DEFAULT_VERIFIER == VERIFIER_PATH
    assert PINNED_ARTIFACTS["verifier"] == (VERIFIER_PATH, VERIFIER_SHA256)
    assert PINNED_ARTIFACTS["contract"] == (CONTRACT_PATH, CONTRACT_SHA256)
    assert (
        SECONDARY_CANONICAL_URLS["contract"]
        == "https://sentrydigest.ricomanifesto.com/contracts/portfolio-primitives-v3.json"
    )
    check_public_path("contracts/portfolio-primitives-v3.json")
    for path in (
        "contracts/portfolio-primitives-verifier-v3.py",
        "contracts/portfolio_primitives_verifier_v3.py",
    ):
        with pytest.raises(StaticArtifactError):
            check_public_path(path)


def test_fetch_portfolio_primitives_succeeds_from_primary_url(tmp_path, capsys):
    from scripts.fetch_portfolio_primitives import fetch_with_fallback

    primary = tmp_path / "primary.json"
    primary.write_bytes(CONTRACT_PATH.read_bytes() + b"\n")
    output = tmp_path / "canonical-contract.json"
    code = fetch_with_fallback(
        artifact="contract",
        canonical_output=output,
        canonical_url=primary.as_uri(),
        rounds=1,
        backoff_seconds=0,
        attempts=1,
        timeout_seconds=1.0,
    )
    captured = capsys.readouterr()
    assert code == 0
    assert output.read_bytes() == primary.read_bytes()
    assert "canonical_primitives_fetch_fallback" not in captured.out
    assert "::warning" not in captured.err


def test_fetch_portfolio_primitives_falls_back_to_secondary_url(tmp_path, capsys):
    from scripts.fetch_portfolio_primitives import fetch_with_fallback

    missing_primary = (tmp_path / "missing-primary.json").resolve().as_uri()
    valid_secondary = CONTRACT_PATH.resolve().as_uri()
    output = tmp_path / "canonical-contract.json"
    code = fetch_with_fallback(
        artifact="contract",
        canonical_output=output,
        canonical_url=missing_primary,
        secondary_url=valid_secondary,
        rounds=1,
        backoff_seconds=0,
        attempts=1,
        timeout_seconds=1.0,
    )
    captured = capsys.readouterr()
    assert code == 0
    assert output.read_bytes() == CONTRACT_PATH.read_bytes()
    assert "canonical_primitives_fetch_fallback" not in captured.out
    assert "::warning" not in captured.err


def test_fetch_portfolio_primitives_falls_back_to_pinned_copy_when_secondary_is_stale(
    tmp_path, capsys
):
    from scripts.fetch_portfolio_primitives import fetch_with_fallback

    missing_primary = (tmp_path / "missing-primary.json").resolve().as_uri()
    stale_secondary_file = tmp_path / "stale-secondary.json"
    stale_secondary_file.write_text('{"stale": true}\n', encoding="utf-8")
    output = tmp_path / "canonical-contract.json"
    code = fetch_with_fallback(
        artifact="contract",
        canonical_output=output,
        canonical_url=missing_primary,
        secondary_url=stale_secondary_file.resolve().as_uri(),
        rounds=1,
        backoff_seconds=0,
        attempts=1,
        timeout_seconds=1.0,
    )
    captured = capsys.readouterr()
    assert code == 0
    assert output.read_bytes() == CONTRACT_PATH.read_bytes()
    assert "::warning" in captured.err
    advisory_line = next(
        line
        for line in captured.out.splitlines()
        if "canonical_primitives_fetch_fallback" in line
    )
    advisory = json.loads(advisory_line.split(": ", 1)[1])
    assert advisory["code"] == "canonical_primitives_fetch_fallback"
    assert advisory["artifact"] == "contract"
    assert advisory["fallback"] == "pinned_local"
    assert advisory["sha256"] == CONTRACT_SHA256


def test_fetch_portfolio_primitives_falls_back_to_pinned_copy_when_origins_unavailable(
    tmp_path, capsys
):
    from scripts.fetch_portfolio_primitives import fetch_with_fallback

    missing_primary = (tmp_path / "missing-primary.json").resolve().as_uri()
    missing_secondary = (tmp_path / "missing-secondary.json").resolve().as_uri()
    output = tmp_path / "canonical-contract.json"
    code = fetch_with_fallback(
        artifact="contract",
        canonical_output=output,
        canonical_url=missing_primary,
        secondary_url=missing_secondary,
        rounds=1,
        backoff_seconds=0,
        attempts=1,
        timeout_seconds=1.0,
    )
    captured = capsys.readouterr()
    assert code == 0
    assert output.read_bytes() == CONTRACT_PATH.read_bytes()
    assert "::warning" in captured.err
    advisory_line = next(
        line
        for line in captured.out.splitlines()
        if "canonical_primitives_fetch_fallback" in line
    )
    advisory = json.loads(advisory_line.split(": ", 1)[1])
    assert advisory["code"] == "canonical_primitives_fetch_fallback"
    assert advisory["artifact"] == "contract"
    assert advisory["fallback"] == "pinned_local"
    assert advisory["sha256"] == CONTRACT_SHA256


def test_fetch_portfolio_primitives_refuses_tampered_pinned_copy(tmp_path, capsys):
    from scripts.fetch_portfolio_primitives import DRIFT_EXIT_CODE, fetch_with_fallback

    missing_primary = (tmp_path / "missing-primary.json").resolve().as_uri()
    tampered = tmp_path / "tampered-contract.json"
    tampered.write_text('{"tampered": true}\n', encoding="utf-8")
    output = tmp_path / "canonical-contract.json"
    code = fetch_with_fallback(
        artifact="contract",
        canonical_output=output,
        canonical_url=missing_primary,
        secondary_url="",
        pinned_artifact=tampered,
        rounds=1,
        backoff_seconds=0,
        attempts=1,
        timeout_seconds=1.0,
    )
    captured = capsys.readouterr()
    assert code == DRIFT_EXIT_CODE == 3
    assert not output.exists()
    assert "::error" in captured.err
    assert "digest mismatch" in captured.err
