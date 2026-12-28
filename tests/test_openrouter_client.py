import asyncio
import hashlib
import json
import traceback
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src.core import openrouter_client as openrouter_client_module
from src.core.opencode_client import parse_model_selection
from src.core.openrouter_client import (
    OpenRouterClient,
    OpenRouterError,
    OpenRouterUnavailable,
)

FREE_MODEL = "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free"


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    return sleep


def generate_with_responses(responses):
    requests = []

    def handler(request):
        requests.append(request)
        response = responses[min(len(requests) - 1, len(responses) - 1)]
        if isinstance(response, Exception):
            raise response
        return response

    client = OpenRouterClient(
        api_key="secret-key", transport=httpx.MockTransport(handler)
    )

    async def generate():
        return await client.generate(
            system_prompt="private system prompt",
            user_prompt="private article contents",
            model=parse_model_selection(FREE_MODEL),
        )

    return generate, requests


def completion():
    return httpx.Response(
        200,
        json={
            "model": FREE_MODEL.removeprefix("openrouter/"),
            "choices": [{"message": {"content": "Generated report"}}],
        },
    )


@pytest.mark.parametrize("content", ["private incomplete report", "", None])
@pytest.mark.parametrize("complete_choice_first", [False, True])
def test_output_limit_rejects_partial_response_without_retry_or_content_logs(
    content, complete_choice_first, no_retry_wait, caplog
):
    from src.core.analysis_errors import classify_analysis_error

    choices = [{"finish_reason": "length", "message": {"content": content}}]
    if complete_choice_first:
        choices.insert(
            0,
            {"finish_reason": "stop", "message": {"content": "private full choice"}},
        )
    generate, requests = generate_with_responses(
        [httpx.Response(200, json={"choices": choices})]
    )

    with pytest.raises(OpenRouterError, match="output token limit") as raised:
        asyncio.run(generate())

    assert len(requests) == 1
    no_retry_wait.assert_not_awaited()
    assert classify_analysis_error(raised.value) == (
        "model_output_limit_exceeded",
        {"http_status": 200, "attempts": 1},
    )
    diagnostics = "".join(traceback.format_exception(raised.value)) + caplog.text
    for private_text in (
        "private incomplete report",
        "private full choice",
        "private article contents",
        "private system prompt",
        "secret-key",
    ):
        assert private_text not in diagnostics


def test_natural_stop_returns_the_complete_response():
    generate, requests = generate_with_responses(
        [
            httpx.Response(
                200,
                json={
                    "model": FREE_MODEL.removeprefix("openrouter/"),
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": "Complete report"},
                        }
                    ],
                },
            )
        ]
    )
    assert asyncio.run(generate()) == "Complete report"
    assert len(requests) == 1


def test_default_analysis_sends_expanded_output_allowance_to_same_model(monkeypatch):
    from src.core import model_client
    from test_analyze_guards import import_analyze_with_stubs

    analyze = import_analyze_with_stubs()
    config = json.loads(
        (Path(__file__).resolve().parents[1] / "config/config.json").read_text()
    )
    requests = []

    def provider(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": requests[-1]["model"],
                "object": "chat.completion",
                "provider": "Nvidia",
                "usage": {
                    "cost": 0,
                    "prompt_tokens": 74796,
                    "completion_tokens": 14000,
                },
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "native_finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "Complete report",
                            "refusal": None,
                        },
                    }
                ],
            },
        )

    def client_with_mock_transport(**kwargs):
        return OpenRouterClient(transport=httpx.MockTransport(provider), **kwargs)

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.delenv("SENTRYINSIGHT_MODEL", raising=False)
    monkeypatch.delenv("SENTRYINSIGHT_FALLBACK_MODEL", raising=False)
    monkeypatch.setattr(model_client, "OpenRouterClient", client_with_mock_transport)
    monkeypatch.setattr(analyze, "build_model_client", model_client.build_model_client)

    result = asyncio.run(
        analyze.analyze_exploitation(
            [
                {
                    "title": "Synthetic",
                    "source": "Synthetic",
                    "link": "https://example.test/report",
                    "content": "A service advisory.",
                }
            ],
            config,
        )
    )

    assert "error" not in result
    assert result["exploitation_report"] == "Complete report"
    [request] = requests
    assert request["max_tokens"] == 96000
    assert "reasoning" not in request
    assert request["model"] == "nvidia/nemotron-3.5-super-vl:free"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"error": {"code": 429, "message": "private"}}),
        httpx.Response(200, json={"error": {"code": "503"}}),
        *[
            httpx.Response(code, json={"error": {"code": code}})
            for code in (408, 429, 500, 502, 503, 504)
        ],
        httpx.ConnectError("secret connection detail"),
    ],
)
def test_retryable_failure_recovers(response, no_retry_wait):
    generate, requests = generate_with_responses([response, completion()])

    assert asyncio.run(generate()) == "Generated report"
    assert len(requests) == 2
    no_retry_wait.assert_awaited_once_with(1.0)


@pytest.mark.parametrize(
    "response, diagnostic",
    [
        (httpx.Response(503, json={"error": {"code": 503}}), "HTTP 503"),
        (httpx.ConnectTimeout("secret timeout"), "OpenRouter API unavailable"),
    ],
)
def test_retry_exhaustion_is_bounded(response, diagnostic, no_retry_wait, caplog):
    generate, requests = generate_with_responses([response])

    with pytest.raises(OpenRouterError, match=diagnostic):
        asyncio.run(generate())

    assert len(requests) == 3
    assert [call.args[0] for call in no_retry_wait.await_args_list] == [1.0, 2.0]
    assert "attempt 3/3" in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.parametrize("code", [400, 401, 402, 403, 404, 413, 422])
@pytest.mark.parametrize("http_status", [200, None])
def test_permanent_errors_are_not_retried(code, http_status, no_retry_wait, caplog):
    generate, requests = generate_with_responses(
        [
            httpx.Response(
                http_status or code,
                json={
                    "error": {
                        "code": code,
                        "message": "secret-key private article contents",
                        "metadata": {"raw": "private system prompt"},
                    }
                },
            )
        ]
    )

    with pytest.raises(OpenRouterError) as raised:
        asyncio.run(generate())

    assert len(requests) == 1
    no_retry_wait.assert_not_awaited()
    diagnostics = str(raised.value) + caplog.text
    assert f"HTTP {http_status or code}" in diagnostics
    assert f"provider_code={code}" in diagnostics
    for private_text in ("secret-key", "private article", "private system", "metadata"):
        assert private_text not in diagnostics


@pytest.mark.parametrize(
    "code", ["secret-key\nforged log", {"private": "payload"}, True, None]
)
def test_unknown_provider_error_is_sanitized_and_not_retried(
    code, no_retry_wait, caplog
):
    generate, requests = generate_with_responses(
        [httpx.Response(200, json={"error": {"code": code, "message": "secret-key"}})]
    )

    with pytest.raises(OpenRouterError, match="provider_code=unknown") as raised:
        asyncio.run(generate())

    assert len(requests) == 1
    no_retry_wait.assert_not_awaited()
    assert "secret-key" not in str(raised.value) + caplog.text
    assert "forged log" not in str(raised.value) + caplog.text


def test_transient_provider_error_diagnostics_do_not_log_payload(caplog):
    generate, requests = generate_with_responses(
        [httpx.Response(200, json={"error": {"code": 503, "message": "secret-key"}})]
    )

    with pytest.raises(OpenRouterError, match="provider_code=503") as raised:
        asyncio.run(generate())

    assert len(requests) == 3
    assert "HTTP 200" in str(raised.value)
    assert "provider_code=503" in caplog.text
    assert "secret-key" not in caplog.text + str(raised.value)


@pytest.mark.parametrize("status", [200, 429, 503])
def test_retry_after_is_honored(status, no_retry_wait):
    generate, requests = generate_with_responses(
        [
            httpx.Response(
                status, headers={"Retry-After": "5"}, json={"error": {"code": 503}}
            ),
            completion(),
        ]
    )

    assert asyncio.run(generate()) == "Generated report"
    assert len(requests) == 2
    no_retry_wait.assert_awaited_once_with(5.0)


def test_long_retry_after_stops_instead_of_retrying_early(no_retry_wait):
    generate, requests = generate_with_responses(
        [
            httpx.Response(
                429, headers={"Retry-After": "3600"}, json={"error": {"code": 429}}
            )
        ]
    )

    with pytest.raises(OpenRouterError, match="HTTP 429"):
        asyncio.run(generate())

    assert len(requests) == 1
    no_retry_wait.assert_not_awaited()


def test_retry_after_http_date_is_honored(no_retry_wait):
    now = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
    retry_at = now + timedelta(seconds=20)
    generate, _ = generate_with_responses(
        [
            httpx.Response(
                503,
                headers={"Retry-After": format_datetime(retry_at)},
                json={"error": {"code": 503}},
            ),
            completion(),
        ]
    )

    with patch("src.core.openrouter_client.datetime") as clock:
        clock.now.return_value = now
        assert asyncio.run(generate()) == "Generated report"
    assert no_retry_wait.await_count == 1
    no_retry_wait.assert_awaited_once_with(20.0)


@pytest.mark.parametrize("error", [{}, {"message": "private provider details"}])
def test_http_transient_error_without_provider_code_stays_uncertain(error):
    generate, requests = generate_with_responses(
        [httpx.Response(503, json={"error": error}), completion()]
    )

    with pytest.raises(OpenRouterError):
        asyncio.run(generate())
    assert len(requests) == 1


def test_permanent_http_status_overrides_transient_provider_code(no_retry_wait):
    generate, requests = generate_with_responses(
        [httpx.Response(401, json={"error": {"code": 503}})]
    )
    with pytest.raises(OpenRouterError):
        asyncio.run(generate())
    assert len(requests) == 1
    no_retry_wait.assert_not_awaited()


def test_transport_traceback_does_not_expose_original_details(caplog):
    generate, _ = generate_with_responses(
        [httpx.ConnectError("private connection secret")]
    )
    with pytest.raises(OpenRouterUnavailable) as raised:
        asyncio.run(generate())
    diagnostics = "".join(traceback.format_exception(raised.value)) + caplog.text
    assert "private connection secret" not in diagnostics


def test_local_protocol_error_is_not_retried(no_retry_wait):
    generate, requests = generate_with_responses(
        [httpx.LocalProtocolError("private header")]
    )
    with pytest.raises(OpenRouterUnavailable):
        asyncio.run(generate())
    assert len(requests) == 1
    no_retry_wait.assert_not_awaited()


@pytest.mark.parametrize("retry_after", ["invalid private value", "NaN", "-1"])
def test_invalid_retry_after_uses_bounded_backoff(retry_after, no_retry_wait):
    generate, _ = generate_with_responses(
        [
            httpx.Response(
                429, headers={"Retry-After": retry_after}, json={"error": {"code": 429}}
            ),
            completion(),
        ]
    )

    assert asyncio.run(generate()) == "Generated report"
    no_retry_wait.assert_awaited_once_with(1.0)


def test_cancelled_request_is_not_retried(no_retry_wait):
    requests = []

    def handler(request):
        requests.append(request)
        raise asyncio.CancelledError()

    client = OpenRouterClient(api_key="test", transport=httpx.MockTransport(handler))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            client.generate(
                system_prompt="",
                user_prompt="",
                model=parse_model_selection(FREE_MODEL),
            )
        )

    assert len(requests) == 1
    no_retry_wait.assert_not_awaited()


class OpenRouterClientTests(unittest.TestCase):
    def test_generate_posts_chat_completion_with_model(self):
        requests = []

        def handler(request):
            requests.append(request)
            payload = json.loads(request.content.decode())
            self.assertEqual(payload["model"], "nvidia/nemotron-3-ultra-550b-a55b:free")
            self.assertEqual(payload["max_tokens"], 1234)
            self.assertEqual(
                payload["messages"][0], {"role": "system", "content": "system"}
            )
            self.assertEqual(
                payload["messages"][1], {"role": "user", "content": "user"}
            )
            return httpx.Response(
                200,
                json={
                    "model": FREE_MODEL.removeprefix("openrouter/"),
                    "choices": [{"message": {"content": "Generated report"}}],
                },
            )

        client = OpenRouterClient(
            api_key="secret-key",
            max_tokens=1234,
            transport=httpx.MockTransport(handler),
        )

        result = asyncio.run(
            client.generate(
                system_prompt="system",
                user_prompt="user",
                model=parse_model_selection(FREE_MODEL),
            )
        )

        self.assertEqual(result, "Generated report")
        self.assertEqual(requests[0].url.path, "/api/v1/chat/completions")
        self.assertEqual(requests[0].headers["Authorization"], "Bearer secret-key")

    def test_generate_redacts_failed_response_body(self):
        def handler(request):
            return httpx.Response(500, text="secret prompt fragment")

        client = OpenRouterClient(
            api_key="secret-key",
            transport=httpx.MockTransport(handler),
        )

        with self.assertRaisesRegex(
            OpenRouterError,
            r"OpenRouter chat completion failed: HTTP 500",
        ) as raised:
            asyncio.run(
                client.generate(
                    system_prompt="system",
                    user_prompt="user",
                    model=parse_model_selection(FREE_MODEL),
                )
            )

        self.assertNotIn("secret prompt fragment", str(raised.exception))
        self.assertNotIn("secret-key", str(raised.exception))

    def test_generate_classifies_connection_failure_as_unavailable(self):
        def handler(request):
            raise httpx.ConnectError("secret connection detail", request=request)

        client = OpenRouterClient(
            api_key="secret-key",
            transport=httpx.MockTransport(handler),
        )

        with self.assertRaisesRegex(
            OpenRouterUnavailable,
            "OpenRouter API unavailable",
        ) as raised:
            asyncio.run(
                client.generate(
                    system_prompt="system",
                    user_prompt="user",
                    model=parse_model_selection(FREE_MODEL),
                )
            )

        self.assertNotIn("secret connection detail", str(raised.exception))

    def test_generate_rejects_non_openrouter_model(self):
        def handler(request):
            raise AssertionError("must not call the API for a non-openrouter model")

        client = OpenRouterClient(
            api_key="secret-key",
            transport=httpx.MockTransport(handler),
        )

        with self.assertRaisesRegex(OpenRouterError, "openrouter"):
            asyncio.run(
                client.generate(
                    system_prompt="system",
                    user_prompt="user",
                    model=parse_model_selection("anthropic/claude-sonnet-4-6"),
                )
            )

    def test_generate_requires_text_output(self):
        def handler(request):
            return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})

        client = OpenRouterClient(
            api_key="secret-key",
            transport=httpx.MockTransport(handler),
        )

        with self.assertRaisesRegex(OpenRouterError, "did not include text output"):
            asyncio.run(
                client.generate(
                    system_prompt="system",
                    user_prompt="user",
                    model=parse_model_selection(FREE_MODEL),
                )
            )


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={}),
        httpx.Response(200, json={"choices": None}),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json=[]),
        httpx.Response(200, text="private invalid JSON"),
        httpx.ReadTimeout("private timeout details"),
    ],
)
def test_ambiguous_provider_completion_is_not_replayed(response, no_retry_wait):
    generate, requests = generate_with_responses([response, completion()])
    with pytest.raises(OpenRouterError):
        asyncio.run(generate())
    assert len(requests) == 1
    no_retry_wait.assert_not_awaited()


def test_usage_records_reasoning_tokens_latency_and_cap_headroom_without_text(caplog):
    client = OpenRouterClient(
        api_key="secret-key",
        max_tokens=32000,
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200,
                json={
                    "model": FREE_MODEL.removeprefix("openrouter/"),
                    "choices": [{"message": {"content": "private report body"}}],
                    "usage": {
                        "prompt_tokens": 62963,
                        "completion_tokens": 30000,
                        "total_tokens": 92963,
                        "cost": 0,
                        "completion_tokens_details": {"reasoning_tokens": 4000},
                        "prompt_tokens_details": {"cached_tokens": "invalid"},
                    },
                },
            )
        ),
    )

    with caplog.at_level("INFO", logger="src.core.openrouter_client"):
        asyncio.run(
            client.generate(
                system_prompt="private system prompt",
                user_prompt="private article contents",
                model=parse_model_selection(FREE_MODEL),
            )
        )

    assert client.last_request["usage"] == {
        "prompt_tokens": 62963,
        "completion_tokens": 30000,
        "reasoning_tokens": 4000,
        "total_tokens": 92963,
        "cost": 0,
    }
    elapsed = client.last_request["elapsed_seconds"]
    assert type(elapsed) is float and elapsed >= 0
    [line] = [r.getMessage() for r in caplog.records if "OpenRouter usage" in r.message]
    summary = json.loads(line.split(": ", 1)[1])
    assert summary["reasoning_tokens"] == 4000
    assert summary["cached_tokens"] is None
    assert summary["max_tokens_used_fraction"] == 0.938
    assert "private" not in caplog.text and "secret-key" not in caplog.text


def _usage_client(usage):
    return OpenRouterClient(
        api_key="secret-key",
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200,
                json={
                    "model": FREE_MODEL.removeprefix("openrouter/"),
                    "choices": [{"message": {"content": "report"}}],
                    "usage": usage,
                },
            )
        ),
    )


def _generate(client):
    return asyncio.run(
        client.generate(
            system_prompt="system",
            user_prompt="user",
            model=parse_model_selection(FREE_MODEL),
        )
    )


def test_top_level_reasoning_count_survives_details_without_that_count():
    client = _usage_client(
        {
            "completion_tokens": 10,
            "reasoning_tokens": 4,
            "completion_tokens_details": {"audio_tokens": 0},
        }
    )

    _generate(client)

    assert client.last_request["usage"] == {
        "completion_tokens": 10,
        "reasoning_tokens": 4,
    }


def test_a_usage_logging_failure_never_changes_the_request_outcome(monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("log sink failed")

    monkeypatch.setattr(openrouter_client_module.logger, "info", broken)
    client = _usage_client({"completion_tokens": 10})

    assert _generate(client) == "report"
    assert client.last_request["usage"] == {"completion_tokens": 10}


def test_reasoning_max_tokens_is_optional_and_off_by_default():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return completion()

    default_client = OpenRouterClient(
        api_key="secret-key",
        max_tokens=96000,
        transport=httpx.MockTransport(handler),
    )
    explicit_client = OpenRouterClient(
        api_key="secret-key",
        max_tokens=96000,
        reasoning_max_tokens=24000,
        transport=httpx.MockTransport(handler),
    )

    assert _generate(default_client) == "Generated report"
    assert _generate(explicit_client) == "Generated report"
    assert "reasoning" not in seen[0]
    assert seen[0]["max_tokens"] == 96000
    assert seen[1]["reasoning"] == {"max_tokens": 24000}

    for bad in (0, -1, 96000, 96001, True, False, "24000", 24000.0):
        with pytest.raises(ValueError, match="reasoning_max_tokens"):
            OpenRouterClient(
                api_key="secret-key",
                max_tokens=96000,
                reasoning_max_tokens=bad,  # type: ignore[arg-type]
            )
    with pytest.raises(ValueError, match="recovery_max_tokens"):
        OpenRouterClient(
            api_key="secret-key",
            max_tokens=96000,
            recovery_max_tokens=64000,
        )


def test_output_limit_recovery_raises_budget_without_capping_reasoning_and_logs_advisory(
    no_retry_wait, caplog
):
    payloads = []
    responses = [
        httpx.Response(
            200,
            json={
                "model": FREE_MODEL.removeprefix("openrouter/"),
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": "private truncated draft"},
                    }
                ],
                "usage": {
                    "prompt_tokens": 74796,
                    "completion_tokens": 96000,
                    "total_tokens": 170796,
                    "cost": 0,
                    "completion_tokens_details": {"reasoning_tokens": 89000},
                },
            },
        ),
        httpx.Response(
            200,
            json={
                "model": FREE_MODEL.removeprefix("openrouter/"),
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "Complete recovered report"},
                    }
                ],
                "usage": {
                    "prompt_tokens": 74796,
                    "completion_tokens": 102000,
                    "completion_tokens_details": {"reasoning_tokens": 95000},
                },
            },
        ),
    ]

    def handler(request):
        payloads.append(json.loads(request.content))
        return responses[len(payloads) - 1]

    client = OpenRouterClient(
        api_key="secret-key",
        max_tokens=96000,
        recovery_max_tokens=131072,
        timeout=1800.0,
        total_timeout=3600.0,
        transport=httpx.MockTransport(handler),
    )

    with caplog.at_level("INFO", logger="src.core.openrouter_client"):
        result = asyncio.run(
            client.generate(
                system_prompt="private system prompt",
                user_prompt="private article contents",
                model=parse_model_selection(FREE_MODEL),
            )
        )

    assert result == "Complete recovered report"
    assert len(payloads) == 2
    assert payloads[0]["max_tokens"] == 96000
    assert payloads[1]["max_tokens"] == 131072
    assert payloads[1]["max_tokens"] >= payloads[0]["max_tokens"]
    assert "reasoning" not in payloads[0]
    assert "reasoning" not in payloads[1]
    assert payloads[1]["messages"][0]["content"] == "private system prompt"
    assert client.last_request["attempts"] == 2
    assert client.last_request["state"] == "response_received"
    no_retry_wait.assert_not_awaited()

    usage_lines = [
        json.loads(r.getMessage().split(": ", 1)[1])
        for r in caplog.records
        if "OpenRouter usage" in r.message
    ]
    assert len(usage_lines) == 2
    assert usage_lines[0]["max_tokens"] == 96000
    assert usage_lines[0]["timeout_seconds"] == 1800.0
    assert usage_lines[0]["max_tokens_used_fraction"] == 1.0
    assert usage_lines[1]["max_tokens"] == 131072
    assert usage_lines[1]["timeout_seconds"] <= 1800.0
    assert usage_lines[1]["max_tokens_used_fraction"] == round(102000 / 131072, 3)

    [line] = [
        r.getMessage()
        for r in caplog.records
        if "OpenRouter output-limit recovery advisory" in r.message
    ]
    advisory = json.loads(line.split(": ", 1)[1])
    assert advisory["event"] == "output_limit_recovery"
    assert advisory["attempt"] == 1
    assert advisory["next_attempt"] == 2
    assert advisory["max_attempts"] == 3
    assert advisory["previous_max_tokens"] == 96000
    assert advisory["recovery_max_tokens"] == 131072
    assert advisory["reasoning_capped"] is False
    assert advisory["attempt_timeout_seconds"] == 1800.0
    assert advisory["next_attempt_timeout_seconds"] <= 1800.0
    assert advisory["usage"]["reasoning_tokens"] == 89000
    assert advisory["usage"]["completion_tokens"] == 96000
    for private_text in (
        "private truncated draft",
        "private system prompt",
        "private article contents",
        "Complete recovered report",
        "secret-key",
    ):
        assert private_text not in caplog.text


def test_two_length_limited_responses_fail_with_output_limit_error(
    no_retry_wait, caplog
):
    from src.core.analysis_errors import classify_analysis_error
    from src.core.attempt_budget import AttemptBudgetError, MemoryAttemptBudget
    from src.core.openrouter_client import OpenRouterOutputLimitExceeded

    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": FREE_MODEL.removeprefix("openrouter/"),
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {
                            "content": f"private truncated attempt {len(payloads)}"
                        },
                    }
                ],
                "usage": {
                    "prompt_tokens": 74796,
                    "completion_tokens": payloads[-1]["max_tokens"],
                    "completion_tokens_details": {"reasoning_tokens": 80000},
                },
            },
        )

    budget = MemoryAttemptBudget()
    client = OpenRouterClient(
        api_key="secret-key",
        max_tokens=96000,
        recovery_max_tokens=131072,
        attempt_budget=budget,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(
        OpenRouterOutputLimitExceeded, match="output token limit"
    ) as raised:
        asyncio.run(
            client.generate(
                system_prompt="private system prompt",
                user_prompt="private article contents",
                model=parse_model_selection(FREE_MODEL),
            )
        )

    assert len(payloads) == 2
    assert [p["max_tokens"] for p in payloads] == [96000, 131072]
    assert all("reasoning" not in p for p in payloads)
    no_retry_wait.assert_not_awaited()
    assert classify_analysis_error(raised.value) == (
        "model_output_limit_exceeded",
        {"http_status": 200, "attempts": 2},
    )
    assert budget.disposition == "permanent_rejection"
    with pytest.raises(AttemptBudgetError):
        _generate(client)
    diagnostics = "".join(traceback.format_exception(raised.value)) + caplog.text
    for private_text in (
        "private truncated attempt 1",
        "private truncated attempt 2",
        "private system prompt",
        "private article contents",
        "secret-key",
    ):
        assert private_text not in diagnostics


@pytest.mark.parametrize("second_finishes", [True, False])
def test_production_analysis_recovers_once_and_fails_on_second_length_limit(
    second_finishes, monkeypatch, tmp_path
):
    from src.core import analyze, model_client

    config = json.loads(
        (Path(__file__).resolve().parents[1] / "config/config.json").read_text()
    )
    config["output_path"] = str(tmp_path / "index.md")
    requests = []

    def provider(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1 or not second_finishes:
            return httpx.Response(
                200,
                json={
                    "model": payload["model"],
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {"content": "TRUNCATED_PARTIAL_MARKER"},
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 74796,
                        "completion_tokens": payload["max_tokens"],
                        "completion_tokens_details": {"reasoning_tokens": 85000},
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "Recovered report"},
                    }
                ],
            },
        )

    def client_with_mock_transport(**kwargs):
        return OpenRouterClient(transport=httpx.MockTransport(provider), **kwargs)

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.delenv("SENTRYINSIGHT_MODEL", raising=False)
    monkeypatch.setattr(model_client, "OpenRouterClient", client_with_mock_transport)
    monkeypatch.setattr(analyze, "build_model_client", model_client.build_model_client)

    result = asyncio.run(
        analyze.analyze_exploitation(
            [
                {
                    "title": "Synthetic",
                    "source": "Synthetic",
                    "link": "https://example.test/report",
                    "content": "A service advisory.",
                }
            ],
            config,
        )
    )

    assert len(requests) == 2
    assert requests[0]["max_tokens"] == 96000
    assert requests[1]["max_tokens"] == 131072
    assert "reasoning" not in requests[0]
    assert "reasoning" not in requests[1]
    assert "TRUNCATED_PARTIAL_MARKER" not in json.dumps(result)
    if second_finishes:
        assert "error" not in result
        assert result["exploitation_report"] == "Recovered report"
    else:
        assert result["error_class"] == "model_output_limit_exceeded"
        assert result["error_detail"] == {"http_status": 200, "attempts": 2}


def test_output_limit_recovery_respects_single_attempt_and_job_timeout_budget(
    monkeypatch, caplog
):
    from src.core.analyze import analysis_timeout_budget
    from src.core.openrouter_client import OpenRouterOutputLimitExceeded

    single_calls = []

    def single_handler(request):
        single_calls.append(request)
        return httpx.Response(
            200,
            json={
                "model": FREE_MODEL.removeprefix("openrouter/"),
                "choices": [
                    {"finish_reason": "length", "message": {"content": "partial"}}
                ],
            },
        )

    single_client = OpenRouterClient(
        api_key="secret-key",
        max_tokens=96000,
        recovery_max_tokens=131072,
        max_attempts=1,
        transport=httpx.MockTransport(single_handler),
    )
    with pytest.raises(OpenRouterOutputLimitExceeded) as raised:
        _generate(single_client)
    assert len(single_calls) == 1
    assert raised.value.attempts == 1

    # Simulate an attempt that leaves less than MIN_RECOVERY_TIMEOUT_SECONDS remaining.
    clock = [1000.0]
    monkeypatch.setattr(openrouter_client_module.time, "monotonic", lambda: clock[0])
    timeout_calls = []

    def slow_handler(request):
        timeout_calls.append(request)
        clock[0] += 100.0
        return httpx.Response(
            200,
            json={
                "model": FREE_MODEL.removeprefix("openrouter/"),
                "choices": [
                    {"finish_reason": "length", "message": {"content": "partial"}}
                ],
            },
        )

    bounded_client = OpenRouterClient(
        api_key="secret-key",
        max_tokens=96000,
        recovery_max_tokens=131072,
        timeout=1800.0,
        total_timeout=180.0,
        transport=httpx.MockTransport(slow_handler),
    )
    with caplog.at_level("WARNING", logger="src.core.openrouter_client"):
        with pytest.raises(OpenRouterOutputLimitExceeded) as raised:
            _generate(bounded_client)
    assert len(timeout_calls) == 1
    assert raised.value.attempts == 1
    assert "timeout_budget_exhausted" in caplog.text

    # When time remains, attempt 2's HTTP timeout is clamped to remaining budget.
    clock[0] = 2000.0
    observed_timeouts = []

    def clamped_handler(request):
        observed_timeouts.append(request.extensions["timeout"]["read"])
        if len(observed_timeouts) == 1:
            clock[0] += 2100.0
            return httpx.Response(
                200,
                json={
                    "model": FREE_MODEL.removeprefix("openrouter/"),
                    "choices": [
                        {"finish_reason": "length", "message": {"content": "partial"}}
                    ],
                },
            )
        return completion()

    clamped_client = OpenRouterClient(
        api_key="secret-key",
        max_tokens=96000,
        recovery_max_tokens=131072,
        timeout=1800.0,
        total_timeout=3600.0,
        transport=httpx.MockTransport(clamped_handler),
    )
    assert _generate(clamped_client) == "Generated report"
    assert observed_timeouts == [1800.0, 1500.0]

    # Budget math keeps initial + recovery attempts well inside the 75-minute CI job.
    per_request, total = analysis_timeout_budget(96000)
    assert per_request == 1800.0
    assert total == 3600.0
    assert analysis_timeout_budget(32000) == (640.0, 1280.0)
    workflow_text = (
        Path(__file__).resolve().parents[1] / ".github/workflows/generate-report.yml"
    ).read_text()
    assert "timeout-minutes: 75" in workflow_text
    assert total <= (75 - 15) * 60


def test_analyze_rejects_invalid_reasoning_max_tokens_before_provider_call(
    monkeypatch, tmp_path
):
    from src.core import analyze

    called = []
    monkeypatch.setattr(
        analyze, "build_model_client", lambda **kwargs: called.append(kwargs)
    )

    result = asyncio.run(
        analyze.analyze_exploitation(
            [
                {
                    "title": "Synthetic",
                    "source": "Synthetic",
                    "link": "https://example.test/report",
                    "content": "A service advisory.",
                }
            ],
            {
                "output_path": str(tmp_path / "index.md"),
                "analysis": {
                    "model": FREE_MODEL,
                    "max_tokens": 96000,
                    "reasoning_max_tokens": 96000,
                },
            },
        )
    )

    assert not called
    assert result["error_class"] == "analysis_exception"
    assert "reasoning_max_tokens" in result["error"]


PRIMARY = FREE_MODEL.removeprefix("openrouter/")
ALTERNATE = "example/secondary:free"
SUPER_VL = "openrouter/nvidia/nemotron-3.5-super-vl:free"
GLM = "z-ai/glm-5.3:free"
PAID = "deepseek/deepseek-v4.1-flash-1214"


def routed_client(
    monkeypatch, responses, *, alternate=f"openrouter/{ALTERNATE}", **options
):
    from src.core.model_client import build_model_client

    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic")
    if alternate is None:
        monkeypatch.delenv("SENTRYINSIGHT_FALLBACK_MODEL", raising=False)
    else:
        monkeypatch.setenv("SENTRYINSIGHT_FALLBACK_MODEL", alternate)
    client = build_model_client(timeout=120, max_tokens=4000, **options)
    payloads = []

    def handle(request):
        payload = json.loads(request.content)
        payloads.append(payload)
        result = responses[len(payloads) - 1]
        if isinstance(result, Exception):
            raise result
        if isinstance(result, int):
            return httpx.Response(result, json={"error": {"code": result}})
        if result is None:
            return httpx.Response(
                200,
                json={
                    "model": payload["model"],
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": "Complete"}}
                    ],
                },
            )
        return result

    client.transport = httpx.MockTransport(handle)
    return client, payloads


def run_report(client, model=FREE_MODEL):
    return asyncio.run(
        client.generate(
            system_prompt="private system",
            user_prompt="private evidence",
            model=parse_model_selection(model),
        )
    )


@pytest.mark.parametrize("code", [429, 503])
def test_free_report_switches_only_inside_existing_budget(
    monkeypatch, code, no_retry_wait
):
    client, sends = routed_client(monkeypatch, [code, None])
    snapshots = []
    client.on_request = lambda value: snapshots.append(value.copy())
    assert run_report(client) == "Complete"
    primary, alternate = sends
    assert primary["model"] == PRIMARY
    assert alternate == {**primary, "model": ALTERNATE}
    assert alternate["provider"] == {
        "allow_fallbacks": False,
        "max_price": {"prompt": 0, "completion": 0, "request": 0, "image": 0},
    }
    assert [s["state"] for s in snapshots] == [
        "reserved",
        "retryable_rejection",
        "reserved",
        "response_received",
    ]
    assert len({s["request_sha256"] for s in snapshots}) == 1
    assert client.last_request["attempts"] == 2
    route = client.last_route_observation()
    assert route.requested_model == PRIMARY
    assert route.selected_model == route.actual_model == ALTERNATE
    no_retry_wait.assert_awaited_once_with(1.0)
    fresh, fresh_sends = routed_client(monkeypatch, [None])
    assert run_report(fresh) == "Complete"
    assert [item["model"] for item in fresh_sends] == [PRIMARY]


def test_explicit_free_backup_and_recovery_share_the_resolved_plan(monkeypatch):
    partial = httpx.Response(
        200,
        json={
            "model": GLM,
            "choices": [{"finish_reason": "length", "message": {"content": "partial"}}],
        },
    )
    client, sends = routed_client(
        monkeypatch,
        [503, partial, None],
        alternate=f"openrouter/{GLM}",
        recovery_max_tokens=8000,
    )
    assert run_report(client, SUPER_VL) == "Complete"
    primary, backup, recovery = sends
    assert primary["model"] == SUPER_VL.removeprefix("openrouter/")
    assert "reasoning" not in primary
    assert backup == {**primary, "model": GLM, "reasoning": {"effort": "low"}}
    assert recovery == {**backup, "max_tokens": 8000}
    assert client.last_route_observation().actual_model == GLM
    identity = {
        "payload": primary,
        "alternate_model": GLM,
        "alternate_reasoning": backup["reasoning"],
        "recovery_max_tokens": recovery["max_tokens"],
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    assert client.last_request["request_sha256"] == hashlib.sha256(encoded).hexdigest()


def test_explicit_free_backup_preserves_explicit_reasoning_limit(monkeypatch):
    client, sends = routed_client(
        monkeypatch,
        [429, None],
        alternate=f"openrouter/{GLM}",
        reasoning_max_tokens=1200,
    )
    assert run_report(client, SUPER_VL) == "Complete"
    assert sends[1] == {**sends[0], "model": GLM}
    assert sends[1]["reasoning"] == {"max_tokens": 1200}


def paid_body():
    return {
        "model": PAID,
        "provider": "DigitalOcean",
        "usage": {
            "prompt_tokens": 10000,
            "completion_tokens": 1000,
            "total_tokens": 11000,
            "is_byok": False,
            "cost": 0.0021,
            "completion_tokens_details": {"reasoning_tokens": 40},
            "prompt_tokens_details": {"cached_tokens": 0},
            "server_tool_use": {"web_search_requests": 0},
        },
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "Complete"},
            }
        ],
    }


@pytest.mark.parametrize("setting,code", [(None, 429), ("", 503), ("  ", 503)])
def test_default_backup_is_one_pinned_text_request(monkeypatch, setting, code):
    client, sends = routed_client(
        monkeypatch, [code, httpx.Response(200, json=paid_body())], alternate=setting
    )
    snapshots = []
    client.on_request = lambda value: snapshots.append(value.copy())
    assert run_report(client, SUPER_VL) == "Complete"
    primary, backup = sends
    assert primary["model"] == SUPER_VL.removeprefix("openrouter/")
    assert primary["provider"]["max_price"] == dict(
        prompt=0, completion=0, request=0, image=0
    )
    assert backup == {
        "model": PAID,
        "messages": primary["messages"],
        "max_tokens": 4000,
        "reasoning": {"effort": "low"},
        "provider": {
            "only": ["digitalocean"],
            "allow_fallbacks": False,
            "require_parameters": True,
            "data_collection": "deny",
            "zdr": True,
            "max_price": {"prompt": 0.15, "completion": 0.60, "request": 0, "image": 0},
        },
    }
    assert len({s["request_sha256"] for s in snapshots}) == 1
    assert [s["state"] for s in snapshots] == [
        "reserved",
        "retryable_rejection",
        "reserved",
        "response_received",
    ]
    assert client.last_route_observation().actual_model == PAID
    assert client.last_request["usage"]["cost"] == 0.0021
    identity = {
        "payload": primary,
        "alternate_model": PAID,
        "alternate_reasoning": backup["reasoning"],
        "paid_backup": {
            "provider": backup["provider"],
            "input_limit": 1048576,
            "reserved_usd": "0.1596864",
            "cap_usd": "0.24",
        },
        "recovery_max_tokens": None,
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    assert client.last_request["request_sha256"] == hashlib.sha256(encoded).hexdigest()
    explicit, _ = routed_client(monkeypatch, [None], alternate=f"openrouter/{GLM}")
    assert run_report(explicit, SUPER_VL) == "Complete"
    assert (
        client.last_request["request_sha256"] != explicit.last_request["request_sha256"]
    )


@pytest.mark.parametrize("tool_cost", [0, None])
def test_standard_paid_usage_breakdown_is_not_an_additional_charge(
    monkeypatch, tool_cost
):
    body = paid_body()
    body["provider"] = "digitalocean"
    body["usage"]["cost_details"] = {
        "upstream_inference_cost": 0.0021,
        "upstream_inference_prompt_cost": 0.0015,
        "upstream_inference_completions_cost": 0.0006,
        "server_tool_cost": tool_cost,
    }
    client, _ = routed_client(
        monkeypatch, [503, httpx.Response(200, json=body)], alternate=None
    )
    assert run_report(client, SUPER_VL) == "Complete"


@pytest.mark.parametrize("cost", [0, 0.1, 0.2359296])
def test_full_paid_reservation_and_discounted_usage(monkeypatch, cost):
    body = paid_body()
    body["usage"].update(
        prompt_tokens=1048576, completion_tokens=131072, total_tokens=1179648, cost=cost
    )
    client, sends = routed_client(
        monkeypatch, [429, httpx.Response(200, json=body)], alternate=None
    )
    client.max_tokens = 131072
    assert run_report(client, SUPER_VL) == "Complete"
    assert sends[1]["max_tokens"] == 131072


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_tokens", 131073),
        ("max_tokens", 0),
        ("max_tokens", 4000.0),
        ("max_tokens", True),
        ("base_url", "https://example.test/api/v1"),
        ("base_url", "https://openrouter.ai/api/v1/other"),
        ("fallback_model", f"openrouter/{PAID}"),
    ],
)
def test_unsafe_paid_plan_rejected_before_reservation(monkeypatch, field, value):
    client, sends = routed_client(monkeypatch, [503, None], alternate=None)
    setattr(client, field, value)
    with pytest.raises(ValueError):
        run_report(client, SUPER_VL)
    assert sends == []
    assert client.attempt_budget.attempt == 0


@pytest.mark.parametrize(
    "path,value",
    [
        ("provider", "Other"),
        ("provider", None),
        ("model", PAID + ":free"),
        ("usage", None),
        ("usage.is_byok", True),
        ("usage.is_byok", None),
        ("usage.is_byok", 0),
        ("usage.cost", None),
        ("usage.cost", True),
        ("usage.cost", "0"),
        ("usage.cost", -1),
        ("usage.cost", 0.00210001),
        ("usage.cost", 0.241),
        ("usage.cost", float("nan")),
        ("usage.cost", float("inf")),
        ("usage.total_tokens", None),
        ("usage.total_tokens", 11000.0),
        ("usage.total_tokens", 1000),
        ("usage.prompt_tokens", True),
        ("usage.prompt_tokens", 0),
        ("usage.completion_tokens", "1000"),
        ("usage.completion_tokens", 1000.0),
        ("usage.completion_tokens_details.reasoning_tokens", 1001),
        ("usage.prompt_tokens_details.cached_tokens", 10001),
        ("usage.server_tool_use.web_search_requests", 1),
        ("usage.cost_details", {"web_search": 0.0001}),
        ("usage.tool_cost", 0.001),
        ("usage.cost_details", {"server_tool_cost": 0.0001}),
        ("usage.cost_details", {"upstream_inference_cost": 0.0022}),
        ("usage.cost_details", {"upstream_inference_prompt_cost": 0.0016}),
        ("usage.cost_details", {"upstream_inference_completions_cost": 0.0007}),
        (
            "usage.cost_details",
            {
                "upstream_inference_cost": 0.001,
                "upstream_inference_prompt_cost": 0.0015,
                "upstream_inference_completions_cost": 0.0006,
            },
        ),
        ("choices.0.message.tool_calls", [{"name": "unwanted"}]),
        ("choices.0.message.content", "   "),
        ("choices.0.message.refusal", "denied"),
        ("choices.0.finish_reason", "length"),
        ("choices.0.native_finish_reason", "content_filter"),
    ],
)
def test_paid_receipt_failure_is_terminal(monkeypatch, path, value):
    body = paid_body()
    target = body
    *parents, key = path.split(".")
    for parent in parents:
        target = target[int(parent)] if parent.isdigit() else target[parent]
    if value is None:
        del target[key]
    else:
        target[key] = value
    response = httpx.Response(200, content=json.dumps(body).encode())
    assert_paid_failure_held(monkeypatch, response)


@pytest.mark.parametrize(
    "failure",
    [
        429,
        503,
        httpx.ReadTimeout("unknown"),
        httpx.ConnectError("unsent"),
        httpx.Response(200, content=b'{"model":"a","model":"b"}'),
    ],
)
def test_paid_transport_failure_is_terminal(monkeypatch, failure):
    assert_paid_failure_held(monkeypatch, failure)


def assert_paid_failure_held(monkeypatch, failure):
    from src.core.attempt_budget import AttemptBudgetError

    client, sends = routed_client(
        monkeypatch, [503, failure, None], alternate=None, recovery_max_tokens=8000
    )
    with pytest.raises(OpenRouterError):
        run_report(client, SUPER_VL)
    assert [p["model"] for p in sends] == [SUPER_VL.removeprefix("openrouter/"), PAID]
    assert client.last_generation is None
    restarted, more = routed_client(
        monkeypatch, [None], alternate=None, recovery_max_tokens=8000
    )
    restarted.attempt_budget = client.attempt_budget
    with pytest.raises(AttemptBudgetError):
        run_report(restarted, SUPER_VL)
    assert more == []


@pytest.mark.parametrize("prompt,completion", [(1048577, 100), (1000, 4001)])
def test_paid_usage_must_fit_reserved_token_limits(monkeypatch, prompt, completion):
    body = paid_body()
    body["usage"].update(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        cost=0,
    )
    assert_paid_failure_held(monkeypatch, httpx.Response(200, json=body))


def test_direct_client_without_report_plan_never_opts_in(monkeypatch):
    client, sends = routed_client(monkeypatch, [503, None], alternate=None)
    client.fallback_model = None
    assert run_report(client, SUPER_VL) == "Complete"
    assert sends[0] == sends[1]


def test_default_backup_keeps_strict_primary_guard(monkeypatch):
    failure = httpx.Response(503, json={"error": {"code": 503}, "refusal": "denied"})
    client, sends = routed_client(monkeypatch, [failure, None], alternate=None)
    with pytest.raises(OpenRouterError):
        run_report(client, SUPER_VL)
    assert len(sends) == 1


def test_custom_backup_replaces_default(monkeypatch):
    client, sends = routed_client(monkeypatch, [429, None])
    assert run_report(client, SUPER_VL) == "Complete"
    assert sends[1] == {**sends[0], "model": ALTERNATE}


@pytest.mark.parametrize(
    "model,setting",
    [(FREE_MODEL, ""), ("openrouter/example/paid", None), (SUPER_VL, " off ")],
)
def test_single_route_preserves_payload_identity_and_retry(monkeypatch, model, setting):
    client, sends = routed_client(monkeypatch, [503, None], alternate=setting)
    assert run_report(client, model) == "Complete"
    assert [item["model"] for item in sends] == [model.removeprefix("openrouter/")] * 2
    original = json.dumps(sends[0], sort_keys=True, separators=(",", ":")).encode()
    assert client.last_request["request_sha256"] == hashlib.sha256(original).hexdigest()


@pytest.mark.parametrize(
    "alternate",
    [
        PRIMARY,
        "example/paid",
        "free",
        "openrouter/auto:free",
        "openrouter/free:free",
        "a/b:free,c/d:free",
    ],
)
def test_invalid_free_plan_fails_before_sending(monkeypatch, alternate):
    with pytest.raises(ValueError, match="free"):
        client, _ = routed_client(
            monkeypatch, [None], alternate=f"openrouter/{alternate}"
        )
        run_report(client)


def test_free_plan_requires_a_free_primary(monkeypatch):
    client, sends = routed_client(monkeypatch, [None])
    with pytest.raises(ValueError, match="free"):
        run_report(client, "openrouter/example/paid")
    assert not sends


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("private"),
        httpx.Response(503),
        httpx.Response(403, json={"error": {"code": 503}}),
        httpx.Response(503, json={"error": {"code": 402}}),
        httpx.Response(503, json={"error": {"code": "503"}}),
        httpx.Response(503, json={"error": {"code": 429}}),
        httpx.Response(503, json={"error": {"code": 503}, "model": ALTERNATE}),
        httpx.Response(503, json={"error": {"code": 503}, "refusal": "policy"}),
        httpx.Response(503, json={"error": {"code": 503, "type": "invalid_request"}}),
        *[
            httpx.Response(503, json={"error": {"code": 503, "metadata": metadata}})
            for metadata in ({"status": 403}, {"status_code": 401}, {"type": "denied"})
        ],
        httpx.Response(503, json={"error": {"code": 503}, "usage": {}}),
        httpx.Response(429, json={"error": {"code": 429}, "choices": []}),
        httpx.Response(
            429, headers={"Retry-After": "31"}, json={"error": {"code": 429}}
        ),
        httpx.Response(200, json={"choices": []}),
    ],
)
def test_configured_alternate_does_not_replay_uncertain_or_denied_work(
    monkeypatch, failure
):
    client, sends = routed_client(monkeypatch, [failure, None])
    with pytest.raises(OpenRouterError):
        run_report(client)
    assert [item["model"] for item in sends] == [PRIMARY]
    assert client.last_route_observation() is None


def test_lost_rejection_acknowledgement_never_switches(monkeypatch):
    from src.core.attempt_budget import AttemptBudgetError

    client, sends = routed_client(monkeypatch, [503, None])
    client.attempt_budget.finish = AsyncMock(side_effect=AttemptBudgetError)
    with pytest.raises(AttemptBudgetError):
        run_report(client)
    assert [item["model"] for item in sends] == [PRIMARY]
    assert client.last_request["state"] == "uncertain"


def test_changed_alternate_cannot_resume_a_reserved_plan(monkeypatch):
    from src.core.attempt_budget import AttemptBudgetError

    first, _ = routed_client(monkeypatch, [503])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        run_report(first)
    restarted, sends = routed_client(
        monkeypatch, [None], alternate="openrouter/other/model:free"
    )
    restarted.attempt_budget = first.attempt_budget
    with pytest.raises(AttemptBudgetError):
        run_report(restarted)
    assert sends == []


def test_alternate_must_resolve_exactly(monkeypatch):
    from src.core.openrouter_client import OpenRouterModelMismatch

    client, sends = routed_client(monkeypatch, [503, completion()])
    with pytest.raises(OpenRouterModelMismatch):
        run_report(client)
    assert [item["model"] for item in sends] == [PRIMARY, ALTERNATE]
    assert client.last_generation is None


def test_output_limit_recovery_stays_on_the_selected_route(monkeypatch):
    partial = httpx.Response(
        200,
        json={
            "model": ALTERNATE,
            "usage": {"cost": 0},
            "choices": [
                {
                    "finish_reason": "length",
                    "native_finish_reason": "MAX_TOKENS",
                    "message": {"content": "partial"},
                }
            ],
        },
    )
    client, sends = routed_client(
        monkeypatch, [503, partial, None], recovery_max_tokens=8000
    )
    assert run_report(client) == "Complete"
    assert [(p["model"], p["max_tokens"]) for p in sends] == [
        (PRIMARY, 4000),
        (ALTERNATE, 4000),
        (ALTERNATE, 8000),
    ]


def test_rejected_alternate_stops_even_with_one_attempt_left(monkeypatch):
    from src.core.attempt_budget import AttemptBudgetError

    client, sends = routed_client(monkeypatch, [503, 429, 503])
    with pytest.raises(OpenRouterError) as raised:
        run_report(client)
    assert [item["model"] for item in sends] == [PRIMARY, ALTERNATE]
    assert raised.value.attempts == 2
    assert client.last_generation is None
    restarted, more = routed_client(monkeypatch, [None])
    restarted.attempt_budget = client.attempt_budget
    with pytest.raises(AttemptBudgetError):
        run_report(restarted)
    assert not more


@pytest.mark.parametrize(
    "model,alternate", [(SUPER_VL, None), (FREE_MODEL, f"openrouter/{ALTERNATE}")]
)
def test_alternate_cannot_start_after_deadline(monkeypatch, model, alternate):
    clock = [0.0]
    monkeypatch.setattr(openrouter_client_module.time, "monotonic", lambda: clock[0])
    client, sends = routed_client(
        monkeypatch, [503, None], total_timeout=140, alternate=alternate
    )

    def snapshot(request):
        if request["attempts"] == 2:
            clock[0] = 145

    client.on_request = snapshot
    with pytest.raises(OpenRouterError):
        run_report(client, model)
    assert [p["model"] for p in sends] == [model.removeprefix("openrouter/")]
    assert client.last_request["state"] == "deferred_rejection"


def test_analysis_keeps_primary_and_actual_report_identity(monkeypatch, tmp_path):
    from src.core import analyze, model_client

    monkeypatch.setenv("SENTRYINSIGHT_MODEL", FREE_MODEL)
    client, sends = routed_client(monkeypatch, [503, None])
    monkeypatch.setattr(model_client, "OpenRouterClient", lambda **_: client)
    monkeypatch.setattr(analyze, "build_model_client", model_client.build_model_client)
    result = asyncio.run(
        analyze.analyze_exploitation(
            [
                {
                    "title": "Synthetic",
                    "source": "Synthetic",
                    "link": "https://example.test/report",
                    "content": "A service advisory.",
                }
            ],
            {"output_path": str(tmp_path / "index.md")},
        )
    )
    assert result["exploitation_report"] == "Complete"
    assert result["model_route"] == {
        "requested_model": PRIMARY,
        "resolved_model": ALTERNATE,
    }
    assert sends[0]["messages"] == sends[1]["messages"]


@pytest.mark.parametrize("reason", ["length", "stop"])
@pytest.mark.parametrize(
    "conflict",
    [
        {"model": PRIMARY},
        {"model": None},
        {"usage": {"cost": 0.01}},
        {"usage": {"cost": False}},
        {"refusal": "denied"},
        {"type": "content_filter"},
        {"status": "failed"},
        {"status_code": 403},
        {"choice": {"type": "error"}},
        {"choice": {"status": "refused"}},
        {"choice": {"message": {"content": "draft", "type": "refusal"}}},
        {"choice": {"message": {"content": "draft", "status": "filtered"}}},
        {"choice": {"error": {"code": 403}}},
        {"choice": {"native_finish_reason": "content_filter"}},
        {"native_finish_reason": "refusal"},
        {"choice": {"message": {"content": "draft", "native_finish_reason": "error"}}},
        {
            "choice": {
                "message": {
                    "content": [{"type": "text", "text": "draft"}, {"type": "refusal"}]
                }
            }
        },
        {"choice": {"message": {"content": "draft", "refusal": "denied"}}},
        {"extra": {"finish_reason": "content_filter"}},
    ],
)
def test_conflicting_completion_cannot_succeed_or_recover(
    monkeypatch, reason, conflict
):
    choice = {"finish_reason": reason, "message": {"content": "draft"}}
    choice.update(conflict.get("choice", {}))
    choices = [choice] + ([conflict["extra"]] if "extra" in conflict else [])
    response = httpx.Response(
        200,
        json={
            "model": ALTERNATE,
            "choices": choices,
            **{k: v for k, v in conflict.items() if k not in ("extra", "choice")},
        },
    )
    client, sends = routed_client(
        monkeypatch, [503, response, None], recovery_max_tokens=8000
    )
    with pytest.raises(OpenRouterError):
        run_report(client)
    assert [p["model"] for p in sends] == [PRIMARY, ALTERNATE]
    assert client.last_generation is None


def test_duplicate_rejection_code_never_replays(monkeypatch):
    response = httpx.Response(429, content=b'{"error":{"code":403,"code":429}}')
    client, sends = routed_client(monkeypatch, [response, None])
    with pytest.raises(OpenRouterError):
        run_report(client)
    assert len(sends) == 1
    assert client.last_request["state"] == "uncertain"


def test_total_deadline_bounds_inflight_transport(monkeypatch):
    client, _ = routed_client(monkeypatch, [], total_timeout=0.05)
    sends = []

    async def slow(request):
        sends.append(request)
        await asyncio.Event().wait()

    client.transport = httpx.MockTransport(slow)
    with pytest.raises(OpenRouterUnavailable):
        asyncio.run(
            asyncio.wait_for(
                client.generate(
                    system_prompt="synthetic",
                    user_prompt="synthetic",
                    model=parse_model_selection(FREE_MODEL),
                ),
                timeout=2,
            )
        )
    assert len(sends) == 1
    assert client.last_request["state"] == "uncertain"


@pytest.mark.parametrize(
    "reason,native",
    [("stop", value) for value in ("length", "max_tokens", "MAX_TOKENS")]
    + [("length", value) for value in ("stop", "STOP", "end_turn")],
)
def test_native_finish_reason_must_agree_before_acceptance_or_recovery(
    monkeypatch, reason, native
):
    response = httpx.Response(
        200,
        json={
            "model": PRIMARY,
            "choices": [
                {
                    "finish_reason": reason,
                    "native_finish_reason": native,
                    "message": {"content": "draft"},
                }
            ],
        },
    )
    client, sends = routed_client(
        monkeypatch, [response, None], recovery_max_tokens=8000
    )
    with pytest.raises(OpenRouterError):
        run_report(client)
    assert len(sends) == 1
    assert client.last_generation is None


def test_single_route_trickle_stream_enforces_attempt_timeout():
    class TrickleStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            loop = asyncio.get_running_loop()
            for _ in range(20):
                tick = loop.create_future()
                loop.call_later(0.04, tick.set_result, None)
                await tick
                yield b" "

        async def aclose(self):
            return None

    sends = 0

    async def handler(_request):
        nonlocal sends
        sends += 1
        return httpx.Response(200, stream=TrickleStream())

    client = OpenRouterClient(
        api_key="secret-key",
        timeout=0.15,
        total_timeout=0.15,
        max_attempts=1,
        fallback_model=None,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(OpenRouterUnavailable, match="OpenRouter time budget exhausted"):
        asyncio.run(
            asyncio.wait_for(
                client.generate(
                    system_prompt="synthetic",
                    user_prompt="synthetic",
                    model=parse_model_selection(FREE_MODEL),
                ),
                timeout=1.0,
            )
        )
    assert sends == 1
