"""Reusable OpenRouter Decisions gateway (`typesafe/jev-1.13`).

Implements strict request batching, response parsing, bounded concurrency,
caller deadline enforcement, ambient-proxy isolation, and guaranteed sibling
task cancellation when any batch fails.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import math
import re
import time
from typing import Any

import httpx

MODEL = "typesafe/jev-1.13"
MODEL_PATTERN = re.compile(r"^typesafe/jev-1\.13(?:[-.][A-Za-z0-9._-]{1,80})?$")
ENDPOINT = "https://openrouter.ai/api/alpha/decisions"
MAX_ARTICLES = 64
MAX_BATCH_ARTICLES = 12
MAX_REQUEST_BYTES = 24000
MAX_RESPONSE_BYTES = 131072
MAX_IN_FLIGHT = 3
PROBABILITY_SUM_TOLERANCE = 0.001
DEFAULT_MIN_PROBABILITY = 0.95
INSUFFICIENT_LABEL = "insufficient_evidence"

DECISION_ERROR_CODES = frozenset(
    {
        "input_limit",
        "deadline",
        "http_error",
        "response_limit",
        "invalid_response",
        "timeout",
        "transport_error",
    }
)

_REQUIRED_ANSWER_KEYS = frozenset({"type", "choice", "probabilities"})
_ALLOWED_ANSWER_KEYS = frozenset({"type", "choice", "probabilities", "confidence"})


class DecisionError(RuntimeError):
    """A static diagnostic code safe to log without provider or article text."""

    def __init__(self, code: str):
        if code not in DECISION_ERROR_CODES:
            code = "invalid_response"
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ArticleDecision:
    index: int
    label: str
    probabilities: dict[str, float]
    confidence: float

    @property
    def probability(self) -> float:
        return self.probabilities[self.label]

    def usable(
        self,
        minimum_probability: float = DEFAULT_MIN_PROBABILITY,
        insufficient_label: str = INSUFFICIENT_LABEL,
    ) -> bool:
        return (
            self.label != insufficient_label and self.probability >= minimum_probability
        )


@dataclass(frozen=True)
class BatchParseResult:
    decisions: tuple[ArticleDecision, ...]
    model: str
    input_tokens: int | None
    output_tokens: int | None
    cost: float | None


@dataclass(frozen=True)
class DecisionExecutionResult:
    """Aggregated ordered decisions across all batches with null-never-zero usage."""

    decisions: tuple[ArticleDecision, ...]
    models: tuple[str, ...]
    input_tokens: int | None
    output_tokens: int | None
    cost: float | None
    usage_missing: int
    elapsed_seconds: float


def _number(value: Any, *, maximum: float | None = None) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise DecisionError("invalid_response")
    if maximum is not None and value > maximum:
        raise DecisionError("invalid_response")
    return float(value)


def _optional_token_count(usage: Mapping[str, Any], key: str) -> int | None:
    if usage.get(key) is None:
        return None
    raw = usage[key]
    if type(raw) is not int or raw < 0:
        raise DecisionError("invalid_response")
    return raw


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DecisionError("invalid_response")
        result[key] = value
    return result


def parse_decision_batch(
    raw: bytes,
    indices: tuple[int, ...],
    *,
    labels: Sequence[str],
) -> BatchParseResult:
    """Strictly parse one batch response; any deviation is ``invalid_response``."""
    label_tuple = tuple(labels)
    label_set = set(label_tuple)
    if (
        not label_tuple
        or len(label_set) != len(label_tuple)
        or not all(isinstance(label, str) and label for label in label_tuple)
    ):
        raise ValueError("labels must be a non-empty sequence of unique strings")

    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(value, dict) or "error" in value:
            raise DecisionError("invalid_response")
        model = value.get("model")
        if not isinstance(model, str) or not MODEL_PATTERN.fullmatch(model):
            raise DecisionError("invalid_response")
        answers = value["answers"]
        if not isinstance(answers, dict) or set(answers) != {
            f"article_{index}" for index in indices
        }:
            raise DecisionError("invalid_response")
        decisions: list[ArticleDecision] = []
        for index in indices:
            answer = answers[f"article_{index}"]
            if not isinstance(answer, dict):
                raise DecisionError("invalid_response")
            answer_keys = set(answer)
            if not (_REQUIRED_ANSWER_KEYS <= answer_keys <= _ALLOWED_ANSWER_KEYS):
                raise DecisionError("invalid_response")
            label = answer["choice"]
            distribution = answer["probabilities"]
            if (
                answer["type"] != "choice"
                or label not in label_set
                or not isinstance(distribution, dict)
                or set(distribution) != label_set
            ):
                raise DecisionError("invalid_response")
            probabilities = {
                key: _number(distribution[key], maximum=1) for key in label_tuple
            }
            if not math.isclose(
                sum(probabilities.values()),
                1.0,
                abs_tol=PROBABILITY_SUM_TOLERANCE,
            ):
                raise DecisionError("invalid_response")
            if probabilities[label] < max(probabilities.values()):
                raise DecisionError("invalid_response")
            confidence = (
                _number(answer["confidence"], maximum=1)
                if "confidence" in answer
                else probabilities[label]
            )
            decisions.append(ArticleDecision(index, label, probabilities, confidence))

        usage = value.get("usage")
        input_tokens: int | None = None
        output_tokens: int | None = None
        cost: float | None = None
        if usage is not None:
            if not isinstance(usage, dict):
                raise DecisionError("invalid_response")
            input_tokens = _optional_token_count(usage, "input_tokens")
            output_tokens = _optional_token_count(usage, "output_tokens")
            if usage.get("cost") is not None:
                cost = _number(usage["cost"])

        return BatchParseResult(
            decisions=tuple(decisions),
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost=cost,
        )
    except DecisionError:
        raise
    except (
        KeyError,
        TypeError,
        ValueError,
        UnicodeError,
        RecursionError,
        OverflowError,
    ) as error:
        raise DecisionError("invalid_response") from error


def build_decision_batches(
    items: Sequence[Mapping[str, Any]],
    *,
    state_builder: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    instructions_template: str,
    criteria: Mapping[str, str],
    model: str = MODEL,
    max_articles: int = MAX_ARTICLES,
    max_batch_articles: int = MAX_BATCH_ARTICLES,
    max_request_bytes: int = MAX_REQUEST_BYTES,
    provider_policy: Mapping[str, Any] | None = None,
) -> list[tuple[bytes, tuple[int, ...]]]:
    """Group positional questions within count and UTF-8 byte limits."""
    if len(items) > max_articles:
        raise DecisionError("input_limit")

    batches: list[tuple[bytes, tuple[int, ...]]] = []
    state: dict[str, Any] = {}
    questions: dict[str, Any] = {}
    indices: list[int] = []

    def encode() -> bytes:
        payload: dict[str, Any] = {
            "model": model,
            "state": state,
            "questions": questions,
        }
        if provider_policy is not None:
            payload["provider"] = dict(provider_policy)
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    for index, raw_item in enumerate(items):
        key = f"article_{index}"
        item = dict(state_builder(raw_item))
        question = {
            "type": "choice",
            "instructions": instructions_template.format(key=key),
            "criteria": dict(criteria),
        }
        previous = encode()
        state[key], questions[key] = item, question
        if indices and (
            len(indices) >= max_batch_articles or len(encode()) > max_request_bytes
        ):
            batches.append((previous, tuple(indices)))
            state, questions, indices = {key: item}, {key: question}, []
        indices.append(index)
        if len(encode()) > max_request_bytes:
            raise DecisionError("input_limit")

    if indices:
        batches.append((encode(), tuple(indices)))
    return batches


async def execute_decision_batches(
    batches: Sequence[tuple[bytes, tuple[int, ...]]],
    *,
    api_key: str,
    labels: Sequence[str],
    timeout: float,
    title: str = "OpenRouter decisions",
    endpoint: str = ENDPOINT,
    transport: httpx.AsyncBaseTransport | None = None,
    max_in_flight: int = MAX_IN_FLIGHT,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
    deadline: float | None = None,
    before_request: Callable[[int, bytes], Awaitable[None]] | None = None,
) -> DecisionExecutionResult:
    """Execute pre-built decision batches with bounded concurrency and cleanup."""
    if not api_key or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("A key and a finite positive timeout are required")
    if type(max_in_flight) is not int or max_in_flight < 1:
        raise ValueError("max_in_flight must be a positive integer")
    if type(max_response_bytes) is not int or max_response_bytes < 1:
        raise ValueError("max_response_bytes must be a positive integer")

    started = time.monotonic()
    if not batches:
        return DecisionExecutionResult((), (), 0, 0, 0.0, 0, 0.0)

    effective_timeout = timeout
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DecisionError("deadline")
        effective_timeout = min(timeout, remaining)

    semaphore = asyncio.Semaphore(max_in_flight)
    try:
        async with (
            asyncio.timeout(effective_timeout),
            httpx.AsyncClient(
                timeout=effective_timeout,
                transport=transport,
                follow_redirects=False,
                trust_env=False,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "X-Title": title,
                },
            ) as client,
        ):

            async def run(
                slot: int, raw: bytes, indices: tuple[int, ...]
            ) -> BatchParseResult:
                async with semaphore:
                    if deadline is not None and deadline - time.monotonic() <= 0:
                        raise DecisionError("deadline")
                    if before_request is not None:
                        await before_request(slot, raw)
                    async with client.stream("POST", endpoint, content=raw) as response:
                        if response.status_code != 200:
                            raise DecisionError("http_error")
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(body) + len(chunk) > max_response_bytes:
                                raise DecisionError("response_limit")
                            body.extend(chunk)
                return parse_decision_batch(bytes(body), indices, labels=labels)

            tasks = [
                asyncio.create_task(run(slot, raw, indices))
                for slot, (raw, indices) in enumerate(batches)
            ]
            try:
                results = await asyncio.gather(*tasks)
            finally:
                # No background decision request may outlive this operation.
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except (TimeoutError, httpx.TimeoutException) as error:
        if deadline is not None and deadline - time.monotonic() <= 0:
            raise DecisionError("deadline") from error
        raise DecisionError("timeout") from error
    except httpx.HTTPError as error:
        raise DecisionError("transport_error") from error

    in_tokens = [result.input_tokens for result in results]
    out_tokens = [result.output_tokens for result in results]
    costs = [result.cost for result in results]
    return DecisionExecutionResult(
        decisions=tuple(
            decision for result in results for decision in result.decisions
        ),
        models=tuple(dict.fromkeys(result.model for result in results)),
        input_tokens=(
            sum(t for t in in_tokens if t is not None)
            if all(t is not None for t in in_tokens)
            else None
        ),
        output_tokens=(
            sum(t for t in out_tokens if t is not None)
            if all(t is not None for t in out_tokens)
            else None
        ),
        cost=(
            sum(c for c in costs if c is not None)
            if all(c is not None for c in costs)
            else None
        ),
        usage_missing=sum(
            result.input_tokens is None or result.cost is None for result in results
        ),
        elapsed_seconds=time.monotonic() - started,
    )
