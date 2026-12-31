"""Unit tests for OpenRouter deterministic policy/safety refusal stop reasons."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from src.core.opencode_client import parse_model_selection
from src.core.openrouter_client import (
    OpenRouterClient,
    OpenRouterError,
    OpenRouterOutputLimitExceeded,
)

FREE_MODEL = "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free"
FREE_MODEL_ID = FREE_MODEL.removeprefix("openrouter/")


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    return sleep


@pytest.mark.parametrize(
    "reason",
    [
        "content_filter",
        "CONTENT_FILTER",
        "safety",
        "SAFETY",
        "refusal",
        "Refusal",
        "recitation",
        "RECITATION",
        "prohibited_content",
        "PROHIBITED_CONTENT",
    ],
)
@pytest.mark.parametrize("field", ["finish_reason", "native_finish_reason"])
@pytest.mark.parametrize("content", [None, "", "I cannot help with that request."])
def test_policy_refusal_stop_reason_is_non_retryable_single_attempt(
    reason, field, content, no_retry_wait
):
    requests = []

    def handler(request):
        requests.append(request)
        choice = {"message": {"content": content}}
        choice[field] = reason
        if field == "native_finish_reason":
            choice["finish_reason"] = "stop"
        return httpx.Response(
            200,
            json={"model": FREE_MODEL_ID, "choices": [choice]},
        )

    client = OpenRouterClient(
        api_key="secret-key",
        max_attempts=3,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(OpenRouterError, match="policy stop reason") as raised:
        asyncio.run(
            client.generate(
                system_prompt="private system prompt",
                user_prompt="private article text",
                model=parse_model_selection(FREE_MODEL),
            )
        )

    assert len(requests) == 1
    assert raised.value.retryable is False
    assert raised.value.request_state == "permanent_rejection"
    assert client.last_request["state"] == "permanent_rejection"
    assert client.last_generation is None
    no_retry_wait.assert_not_awaited()
    for leaked in ("secret-key", "private system", "private article", "I cannot help"):
        assert leaked not in str(raised.value)


def test_policy_refusal_preserves_length_output_limit_behavior(no_retry_wait):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "model": FREE_MODEL_ID,
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": "truncated text"},
                    }
                ],
            },
        )

    client = OpenRouterClient(
        api_key="secret-key",
        max_attempts=3,
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(OpenRouterOutputLimitExceeded):
        asyncio.run(
            client.generate(
                system_prompt="system",
                user_prompt="user",
                model=parse_model_selection(FREE_MODEL),
            )
        )

    assert len(requests) == 1
    no_retry_wait.assert_not_awaited()
