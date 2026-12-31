"""Direct OpenRouter client with one admission-backed budget for every send."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from typing import Any, Callable

import httpx

from .attempt_budget import AttemptBudget, MemoryAttemptBudget
from .model_config import uses_paid_backup
from .report_backup import BACKUP_MODEL, reserve_backup, valid_backup_usage
from .model_route_provenance import ModelRouteObservation, ModelRoutePurpose
from .opencode_client import ModelSelection
from .retry_policy import (
    MAX_ATTEMPTS,
    MAX_RETRY_DELAY,
    is_unprocessed,
    retry_decision,
)
from .paid_verification import active_verification

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_API_KEY_ENV_VAR = "OPENROUTER_API_KEY"
RETRYABLE_CODES = {408, 429, 500, 502, 503, 504}
_PERMANENT_CODES = {400, 401, 402, 403, 404, 413, 422}
POLICY_REFUSAL_STOP_REASONS = frozenset(
    {
        "content_filter",
        "safety",
        "refusal",
        "recitation",
        "prohibited_content",
    }
)
USAGE_KEYS = (
    "prompt_tokens",
    "cached_tokens",
    "completion_tokens",
    "reasoning_tokens",
    "total_tokens",
    "cost",
)
MIN_RECOVERY_TIMEOUT_SECONDS = 120.0
FREE_ROUTE_MAX_COMPLETION_TOKENS = 131072
logger = logging.getLogger(__name__)


def validate_reasoning_max_tokens(
    reasoning_max_tokens: int | None, max_tokens: int
) -> int | None:
    """Validate an optional reasoning token ceiling against ``max_tokens``."""
    if reasoning_max_tokens is None:
        return None
    if (
        type(reasoning_max_tokens) is not int
        or type(max_tokens) is not int
        or not 0 < reasoning_max_tokens < max_tokens
    ):
        raise ValueError(
            "reasoning_max_tokens must be an integer between 1 and max_tokens - 1"
        )
    return reasoning_max_tokens


def route_observation_from_generation(
    generation: Mapping[str, str] | None,
    *,
    provider: str = "OpenRouter",
    purpose: ModelRoutePurpose = ModelRoutePurpose.GENERATION,
) -> ModelRouteObservation | None:
    """Convert an OpenRouter generation metadata dict to a route observation."""
    if not generation:
        return None
    requested = str(generation.get("requested_model") or "").strip()
    resolved = str(generation.get("resolved_model") or "").strip()
    if not requested:
        return None
    return ModelRouteObservation(
        requested_model=requested,
        selected_model=resolved or requested,
        actual_model=resolved or None,
        provider=provider,
        purpose=purpose,
    )


class OpenRouterError(RuntimeError):
    """Fixed diagnostic message plus bounded provider and attempt metadata."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        http_status: int | None = None,
        provider_code: int | None = None,
        request_state: str = "uncertain",
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.http_status = http_status
        self.provider_code = provider_code
        self.request_state = request_state
        self.attempts: int | None = None
        # Seconds to wait before another request, once the client computed it.
        self.retry_delay: float | None = None


class OpenRouterUnavailable(OpenRouterError):
    """Transport could not deliver a usable response."""


class OpenRouterModelMismatch(OpenRouterError):
    """Resolved model differs from the requested model."""


class OpenRouterOutputLimitExceeded(OpenRouterError):
    """Provider returned partial output after reaching the output limit."""


def _report_alternate(primary: str, configured: str | None) -> str | None:
    """Explicit alternate settings remain limited to distinct free routes."""
    if uses_paid_backup(f"openrouter/{primary}", configured):
        return BACKUP_MODEL
    if not configured or configured.lower() == "off":
        return None
    alternate = configured.removeprefix("openrouter/")
    if (
        alternate == configured
        or alternate == primary
        or not all(
            len(name) <= 256
            and not name.startswith("openrouter/")
            and re.fullmatch(r"[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9._-]*:free", name)
            for name in (primary, alternate)
        )
    ):
        raise ValueError(
            "Report routing requires two distinct explicit OpenRouter :free models"
        )
    return alternate


def _confirmed_rejection(
    payload: dict, model: str, status: int, code: int | None
) -> bool:
    """Accept only unambiguous error envelopes for a multi-model request."""
    error = payload["error"]
    metadata = error.get("metadata", {})
    return (
        type(error["code"]) is int
        and (status == code or status == 200)
        and payload.keys() <= {"error", "model", "user_id"}
        and payload.get("model", model) == model
        and error.keys() <= {"code", "message", "metadata"}
        and isinstance(error.get("message", ""), str)
        and isinstance(metadata, dict)
        and metadata.keys() <= {"provider_name", "is_byok"}
        and isinstance(metadata.get("provider_name", ""), str)
        and metadata.get("is_byok", False) is False
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field")
    return result


def _policy_refusal_stop_reason(payload: Mapping[str, Any]) -> str | None:
    """Return a normalized deterministic policy/safety refusal stop reason, if any."""
    parts: list[Mapping[str, Any]] = [payload]
    choices = payload.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if isinstance(choice, Mapping):
                parts.append(choice)
                message = choice.get("message")
                if isinstance(message, Mapping):
                    parts.append(message)
    for part in parts:
        for field in ("finish_reason", "native_finish_reason"):
            value = part.get(field)
            if isinstance(value, str):
                normalized = value.strip().casefold()
                if normalized in POLICY_REFUSAL_STOP_REASONS:
                    return normalized
    return None


def _check_routed_response(
    response: httpx.Response, model: str, max_tokens: int
) -> None:
    """Validate the whole envelope before trusting text or a truncation signal."""
    paid = model == BACKUP_MODEL
    try:
        body = response.json(
            object_pairs_hook=_unique_object, parse_float=Decimal if paid else float
        )
    except (ValueError, InvalidOperation):
        raise OpenRouterError("Ambiguous OpenRouter response") from None
    if not response.is_success or not isinstance(body, dict) or "error" in body:
        # Normal error classification still owns the rejection and retry policy.
        return
    if body.get("model") != model:
        raise OpenRouterModelMismatch(
            "OpenRouter resolved model does not match the requested model",
            http_status=response.status_code,
            request_state="permanent_rejection",
        )
    usage = body.get("usage", {})
    choices = body.get("choices")
    if paid:
        if not valid_backup_usage(body, max_tokens):
            raise OpenRouterError("Unverified paid report usage or provider")
    elif (
        not isinstance(usage, dict)
        or type(usage.get("cost", 0)) not in (int, float)
        or usage.get("cost", 0) != 0
    ):
        raise OpenRouterError("Invalid free report response")
    if (
        response.status_code != 200
        or not isinstance(choices, list)
        or len(choices) != 1
        or not isinstance(choices[0], dict)
    ):
        raise OpenRouterError("Invalid report response")
    choice = choices[0]
    message = choice.get("message")
    refusal_reason = _policy_refusal_stop_reason(body)
    if refusal_reason is not None:
        raise OpenRouterError(
            f"OpenRouter response refused by policy stop reason: {refusal_reason}",
            retryable=False,
            http_status=response.status_code,
            request_state="permanent_rejection",
        )
    reason = choice.get("finish_reason")
    if not isinstance(message, dict) or reason not in ("stop", "length"):
        raise OpenRouterError("Unconfirmed report completion")
    if paid and (
        message.get("role", "assistant") != "assistant"
        or any(
            part.get(field) is not None
            for part in (body, choice, message)
            for field in (
                "tool_calls",
                "function_call",
                "images",
                "audio",
                "attachments",
            )
        )
    ):
        raise OpenRouterError("Invalid paid report content")
    native_reasons = (
        (None, "stop", "end_turn", "STOP")
        if reason == "stop"
        else (None, "length", "max_tokens", "MAX_TOKENS")
    )
    if not isinstance(message.get("content"), str) or any(
        part.get("finish_reason", reason) != reason
        or part.get("native_finish_reason") not in native_reasons
        or part.get("type") not in (None, "chat.completion", "message", "text")
        or part.get("status") not in (None, 200, "ok", "success")
        or part.get("status_code") not in (None, 200)
        or part.get("code") not in (None, 200)
        or part.get("refusal") is not None
        or "error" in part
        or "content_filter" in part
        for part in (body, choice, message)
    ):
        raise OpenRouterError("Unconfirmed report completion")


class OpenRouterClient:
    def __init__(
        self,
        *,
        api_key: str,
        max_tokens: int = 4000,
        recovery_max_tokens: int | None = None,
        reasoning_max_tokens: int | None = None,
        base_url: str = OPENROUTER_BASE_URL,
        timeout: float = 120.0,
        total_timeout: float | None = None,
        output_limit_recovery: bool | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        max_attempts: int = MAX_ATTEMPTS,
        attempt_budget: AttemptBudget | None = None,
        fallback_model: str | None = None,
        on_request: Callable[[dict], None] | None = None,
    ) -> None:
        if type(max_attempts) is not int or not 1 <= max_attempts <= MAX_ATTEMPTS:
            raise ValueError("max_attempts must be between 1 and 3")
        if recovery_max_tokens is not None and (
            type(recovery_max_tokens) is not int
            or type(max_tokens) is not int
            or recovery_max_tokens < max_tokens
        ):
            raise ValueError(
                "recovery_max_tokens must be an integer greater than or equal to max_tokens"
            )
        validated_reasoning = validate_reasoning_max_tokens(
            reasoning_max_tokens, max_tokens
        )
        if total_timeout is not None and (
            type(total_timeout) not in (int, float)
            or not math.isfinite(total_timeout)
            or total_timeout <= 0
        ):
            raise ValueError("total_timeout must be a positive finite number")
        if (
            output_limit_recovery is not None
            and type(output_limit_recovery) is not bool
        ):
            raise ValueError("output_limit_recovery must be a boolean")
        self.api_key = api_key
        self.max_tokens = max_tokens
        self.recovery_max_tokens = recovery_max_tokens
        self.reasoning_max_tokens = validated_reasoning
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.total_timeout = float(total_timeout) if total_timeout is not None else None
        self.output_limit_recovery = (
            recovery_max_tokens is not None
            if output_limit_recovery is None
            else output_limit_recovery
        )
        self.transport = transport
        self.max_attempts = max_attempts
        self.verification = active_verification()
        self.fallback_model = None if self.verification else fallback_model
        if self.verification:
            self.verification.assert_key(api_key)
        self.attempt_budget = (
            self.verification.bridge
            if self.verification
            else attempt_budget or MemoryAttemptBudget()
        )
        self.on_request = on_request
        self.last_generation: dict[str, str] | None = None
        self.last_request: dict = {}
        self._last_attempt_max_tokens: int = max_tokens
        self._last_attempt_timeout: float | None = None

    def last_route_observation(
        self,
        *,
        purpose: ModelRoutePurpose = ModelRoutePurpose.GENERATION,
    ) -> ModelRouteObservation | None:
        """Return structured route provenance for the most recent completion."""
        return route_observation_from_generation(
            self.last_generation,
            purpose=purpose,
        )

    def _payload(
        self,
        system_prompt: str,
        user_prompt: str,
        model_id: str,
        *,
        max_tokens: int | None = None,
        reasoning: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model_id,
            "max_tokens": self.max_tokens if max_tokens is None else max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if reasoning is not None:
            payload["reasoning"] = dict(reasoning)
        if model_id.endswith(":free") or model_id == "openrouter/free":
            payload["provider"] = {
                "allow_fallbacks": False,
                "max_price": {"prompt": 0, "completion": 0, "request": 0, "image": 0},
            }
        if self.verification:
            payload["provider"] = self.verification.provider_policy("report")
        return payload

    def _recovery_budget(self, current_max_tokens: int, model_id: str) -> int:
        """Return the output token budget for the one recovery attempt (never lower)."""
        if self.verification:
            return current_max_tokens
        if self.recovery_max_tokens is not None:
            return max(current_max_tokens, self.recovery_max_tokens)
        if model_id.endswith(":free") or model_id == "openrouter/free":
            return max(current_max_tokens, FREE_ROUTE_MAX_COMPLETION_TOKENS)
        return current_max_tokens

    def _log_output_limit_advisory(self, advisory: dict[str, Any]) -> None:
        """Log bounded recovery metadata without prompt or response text."""
        try:
            logger.warning(
                "OpenRouter output-limit recovery advisory: %s",
                json.dumps(advisory, sort_keys=True),
            )
        except Exception:  # noqa: BLE001 - logging must not alter delivery
            pass

    def _snapshot(self):
        if self.on_request is not None:
            self.on_request(self.last_request)

    async def _complete_attempt(self, reservation, disposition, delay):
        self.last_request["state"] = disposition
        # A failed snapshot leaves the ledger reservation unresolved. Sending
        # another request cannot be justified by a missing local receipt.
        self._snapshot()
        try:
            await self.attempt_budget.finish(
                reservation,
                disposition,
                retry_after=(
                    delay if disposition in {"not_sent", "retryable_rejection"} else 0
                ),
            )
        except BaseException:
            self.last_request.update(state="uncertain", unprocessed=False)
            self._snapshot()
            raise

    async def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: ModelSelection | None = None,
        title: str = "Report generation",
    ) -> str:
        if model is None or model.provider_id != "openrouter":
            raise OpenRouterError("OpenRouter calls require an openrouter/* model")
        self.last_generation = None
        current_max_tokens = self.max_tokens
        current_reasoning: dict[str, Any] | None = (
            {"max_tokens": self.reasoning_max_tokens}
            if self.reasoning_max_tokens is not None
            else None
        )
        payload = self._payload(
            system_prompt,
            user_prompt,
            model.model_id,
            max_tokens=current_max_tokens,
            reasoning=current_reasoning,
        )
        alternate = _report_alternate(model.model_id, self.fallback_model)
        # Reserve one logical request. Bind all paid terms before the first
        # send and preserve existing single-route and explicit free identities.
        identity = payload
        backup = None
        alternate_reasoning: dict[str, Any] | None = current_reasoning
        if alternate:
            identity = {
                "payload": payload,
                "alternate_model": alternate,
                "recovery_max_tokens": (
                    self._recovery_budget(current_max_tokens, model.model_id)
                    if self.output_limit_recovery
                    else None
                ),
            }
            if alternate == BACKUP_MODEL:
                if (
                    self.base_url != OPENROUTER_BASE_URL
                    or type(system_prompt) is not str
                    or type(user_prompt) is not str
                ):
                    raise ValueError(
                        "Paid backup requires direct OpenRouter text requests"
                    )
                backup = reserve_backup(current_max_tokens)
                identity["paid_backup"] = backup
            if backup or (
                alternate == "z-ai/glm-5.3:free" and current_reasoning is None
            ):
                alternate_reasoning = {"effort": "low"}
                identity["alternate_reasoning"] = alternate_reasoning
        request_sha256 = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        output_limit_recovered = False
        unprocessed = True
        deadline = (
            time.monotonic() + self.total_timeout
            if self.total_timeout is not None
            else None
        )
        async with httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            transport=self.transport,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "X-Title": title,
            },
        ) as client:
            while True:
                if self.verification:
                    current_reasoning_cap = (
                        current_reasoning.get("max_tokens")
                        if isinstance(current_reasoning, dict)
                        else None
                    )
                    await self.verification.assert_report(
                        model.model_id,
                        current_max_tokens,
                        reasoning_max_tokens=current_reasoning_cap,
                    )
                reservation = await self.attempt_budget.reserve(
                    request_sha256, self.max_attempts
                )
                attempt = reservation["attempt"]
                self.last_request = {
                    "state": "reserved",
                    "attempts": attempt,
                    "limit": self.max_attempts,
                    "request_sha256": request_sha256,
                    "http_status": None,
                    "provider_code": None,
                    "usage": None,
                    "elapsed_seconds": None,
                }
                # This must succeed before entering the network operation.
                self._snapshot()
                response = None
                error = None
                disposition = "uncertain"
                delay = 0.0
                text = ""
                recover_now = False
                attempt_timeout = (
                    min(self.timeout, max(0.0, deadline - time.monotonic()))
                    if deadline is not None
                    else self.timeout
                )
                self._last_attempt_max_tokens = current_max_tokens
                self._last_attempt_timeout = round(attempt_timeout, 1)
                try:
                    if self.verification:
                        self.verification.check_deadline()
                    if attempt_timeout <= 0:
                        raise OpenRouterUnavailable(
                            "OpenRouter time budget exhausted",
                            request_state="deferred_rejection",
                        )
                    started = time.monotonic()
                    try:
                        # HTTPX timeouts bound inactivity, not a continuously
                        # streaming response. Keep the entire send within budget.
                        async with asyncio.timeout(attempt_timeout):
                            response = await client.post(
                                "/chat/completions",
                                json=payload,
                                timeout=attempt_timeout,
                            )
                    except TimeoutError:
                        raise OpenRouterUnavailable(
                            "OpenRouter time budget exhausted"
                        ) from None
                    except httpx.TransportError as exc:
                        unsent = isinstance(
                            exc,
                            (
                                httpx.ConnectError,
                                httpx.ConnectTimeout,
                                httpx.PoolTimeout,
                            ),
                        )
                        raise OpenRouterUnavailable(
                            "OpenRouter API unavailable",
                            retryable=unsent,
                            request_state="not_sent" if unsent else "uncertain",
                        ) from None
                    if alternate:
                        _check_routed_response(
                            response, payload["model"], current_max_tokens
                        )
                    self.last_request.update(
                        http_status=response.status_code,
                        usage=self._usage(response),
                        elapsed_seconds=round(time.monotonic() - started, 3),
                    )
                    self._log_usage()
                    text = self._response_text(response)
                    resolved = response.json().get("model")
                    if (
                        not isinstance(resolved, str)
                        or len(resolved) > 256
                        or re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._:+-]+", resolved)
                        is None
                        or resolved != payload["model"]
                    ):
                        raise OpenRouterModelMismatch(
                            "OpenRouter resolved model does not match the requested model",
                            http_status=response.status_code,
                            request_state="permanent_rejection",
                        )
                    disposition = "response_received"
                except OpenRouterOutputLimitExceeded as failure:
                    error = failure
                    self.last_request["provider_code"] = failure.provider_code
                    remaining = (
                        deadline - time.monotonic() if deadline is not None else None
                    )
                    min_recovery = min(MIN_RECOVERY_TIMEOUT_SECONDS, self.timeout)
                    can_recover = (
                        self.output_limit_recovery
                        and not (backup and payload["model"] == alternate)
                        and not output_limit_recovered
                        and attempt < self.max_attempts
                    )
                    has_time = remaining is None or remaining >= min_recovery
                    if can_recover and has_time:
                        next_max_tokens = self._recovery_budget(
                            current_max_tokens, payload["model"]
                        )
                        next_attempt_timeout = (
                            min(self.timeout, remaining)
                            if remaining is not None
                            else self.timeout
                        )
                        self._log_output_limit_advisory(
                            {
                                "event": "output_limit_recovery",
                                "attempt": attempt,
                                "next_attempt": attempt + 1,
                                "max_attempts": self.max_attempts,
                                "previous_max_tokens": current_max_tokens,
                                "recovery_max_tokens": next_max_tokens,
                                "reasoning_capped": current_reasoning is not None,
                                "attempt_timeout_seconds": round(attempt_timeout, 1),
                                "next_attempt_timeout_seconds": round(
                                    next_attempt_timeout, 1
                                ),
                                "usage": self.last_request.get("usage"),
                                "elapsed_seconds": self.last_request.get(
                                    "elapsed_seconds"
                                ),
                                "remaining_timeout_seconds": (
                                    round(remaining, 1)
                                    if remaining is not None
                                    else None
                                ),
                            }
                        )
                        output_limit_recovered = True
                        current_max_tokens = next_max_tokens
                        payload = self._payload(
                            system_prompt,
                            user_prompt,
                            payload["model"],
                            max_tokens=current_max_tokens,
                            reasoning=current_reasoning,
                        )
                        disposition = "retryable_rejection"
                        delay = 0.0
                        recover_now = True
                    else:
                        if can_recover and not has_time:
                            self._log_output_limit_advisory(
                                {
                                    "event": "output_limit_recovery_skipped",
                                    "reason": "timeout_budget_exhausted",
                                    "attempt": attempt,
                                    "max_attempts": self.max_attempts,
                                    "previous_max_tokens": current_max_tokens,
                                    "attempt_timeout_seconds": round(
                                        attempt_timeout, 1
                                    ),
                                    "usage": self.last_request.get("usage"),
                                    "elapsed_seconds": self.last_request.get(
                                        "elapsed_seconds"
                                    ),
                                    "remaining_timeout_seconds": (
                                        round(max(0.0, remaining), 1)
                                        if remaining is not None
                                        else None
                                    ),
                                }
                            )
                        disposition = failure.request_state
                        delay = 0.0
                except OpenRouterError as failure:
                    if (
                        alternate
                        and failure.request_state == "retryable_rejection"
                        and response is not None
                        and not _confirmed_rejection(
                            response.json(),
                            payload["model"],
                            response.status_code,
                            failure.provider_code,
                        )
                    ):
                        failure.request_state = "uncertain"
                        failure.retryable = False
                    error = failure
                    disposition = failure.request_state
                    self.last_request["provider_code"] = failure.provider_code
                    delay = self._retry_delay(response, attempt)
                    failure.retry_delay = delay
                    if disposition in {"not_sent", "retryable_rejection"} and (
                        payload["model"] == alternate
                        or not math.isfinite(delay)
                        or delay > MAX_RETRY_DELAY
                    ):
                        disposition = "deferred_rejection"
                    if (
                        deadline is not None
                        and disposition in {"not_sent", "retryable_rejection"}
                        and deadline - time.monotonic() - delay
                        < min(30.0, self.timeout)
                    ):
                        disposition = "deferred_rejection"
                finally:
                    # One send that may have run marks the whole request.
                    unprocessed = unprocessed and is_unprocessed(
                        disposition,
                        http_status=self.last_request["http_status"],
                        provider_code=self.last_request["provider_code"],
                    )
                    self.last_request["unprocessed"] = unprocessed
                    # Unexpected exceptions and cancellation retain uncertainty.
                    # A lost completion acknowledgement never permits a send.
                    await self._complete_attempt(reservation, disposition, delay)
                if error is None:
                    self.last_generation = {
                        "requested_model": model.model_id,
                        "resolved_model": payload["model"],
                    }
                    if alternate:
                        logger.info("OpenRouter report route: %s", self.last_generation)
                    return text
                error.attempts = attempt
                if recover_now:
                    continue
                advice = retry_decision(
                    disposition, attempts=attempt, limit=self.max_attempts, delay=delay
                )
                if not error.retryable or advice["action"] != "retry_after":
                    logger.error(
                        "OpenRouter attempt %d/%d failed: %s; stopping",
                        attempt,
                        self.max_attempts,
                        error,
                    )
                    raise error
                logger.warning(
                    "OpenRouter attempt %d/%d failed: %s; retrying in %.1fs",
                    attempt,
                    self.max_attempts,
                    error,
                    delay,
                )
                await asyncio.sleep(delay)
                # Only a confirmed capacity rejection can change the route.
                # Keep any output-limit recovery on the model that started it.
                if (
                    alternate
                    and not output_limit_recovered
                    and payload["model"] == model.model_id
                    and error.http_status in {429, 503}
                    and error.provider_code == error.http_status
                ):
                    current_reasoning = alternate_reasoning
                    payload = self._payload(
                        system_prompt,
                        user_prompt,
                        alternate,
                        max_tokens=current_max_tokens,
                        reasoning=current_reasoning,
                    )
                    if backup:
                        client.cookies.clear()
                        payload["provider"] = backup["provider"]

    def _log_usage(self) -> None:
        """One bounded line per response: token counts, latency and cap headroom.

        Generation time is dominated by output decoding, so the log records
        what bounds it: output and reasoning tokens, the observed output rate
        and how close the response came to ``max_tokens``. No text is logged.
        Diagnostics never change the request outcome, so a failure here is
        swallowed.
        """
        try:
            self._write_usage_log()
        except Exception:  # noqa: BLE001 - logging must not alter delivery
            pass

    def _write_usage_log(self) -> None:
        usage = self.last_request.get("usage") or {}
        elapsed = self.last_request.get("elapsed_seconds")
        completion = usage.get("completion_tokens")
        attempt_max_tokens = self._last_attempt_max_tokens
        summary = {
            "http_status": self.last_request.get("http_status"),
            "attempt": self.last_request.get("attempts"),
            "max_tokens": attempt_max_tokens,
            "timeout_seconds": self._last_attempt_timeout,
            "elapsed_seconds": elapsed,
            **{key: usage.get(key) for key in USAGE_KEYS},
            "output_tokens_per_second": (
                round(completion / elapsed, 1)
                if type(completion) is int and elapsed
                else None
            ),
            "max_tokens_used_fraction": (
                round(completion / attempt_max_tokens, 3)
                if type(completion) is int and attempt_max_tokens
                else None
            ),
        }
        logger.info("OpenRouter usage: %s", json.dumps(summary, sort_keys=True))

    @staticmethod
    def _usage(response: httpx.Response) -> dict | None:
        try:
            payload = response.json()
        except ValueError:
            return None
        if not isinstance(payload, dict) or type(payload.get("usage")) is not dict:
            return None
        raw = payload["usage"]
        # Reasoning and cached-prompt counts arrive nested; keep them flat.
        nested = {
            "reasoning_tokens": ("completion_tokens_details", "reasoning_tokens"),
            "cached_tokens": ("prompt_tokens_details", "cached_tokens"),
        }
        flat: dict[str, Any] = dict(raw)
        for key, (parent, child) in nested.items():
            details = raw.get(parent)
            if type(details) is dict and child in details:
                flat[key] = details[child]
        return {
            key: value
            for key in USAGE_KEYS
            if isinstance(value := flat.get(key), (int, float))
            and not isinstance(value, bool)
            and 0 <= value <= 2**63
            and math.isfinite(value)
        }

    @staticmethod
    def _retry_delay(response: httpx.Response | None, attempt: int) -> float:
        """Honor Retry-After; the caller stops if the wait exceeds our budget."""
        longest = float(2 ** (attempt - 1))
        # A repeated header is read on its own, because joined ones are unusable.
        headers = [] if response is None else response.headers.get_list("Retry-After")
        for value in headers:
            try:
                delay = float(value)
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(value)
                    delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    continue
            if delay > longest:
                longest = delay
        return longest

    def _response_text(self, response: httpx.Response) -> str:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        has_error = isinstance(payload, dict) and "error" in payload
        if not response.is_success or has_error:
            code = None
            raw_error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(raw_error, dict):
                candidate = raw_error.get("code")
                if type(candidate) is str and re.fullmatch(r"[0-9]{3}", candidate):
                    candidate = int(candidate)
                if type(candidate) is int and 100 <= candidate <= 599:
                    code = candidate
            transient_status = (
                response.is_success or response.status_code in RETRYABLE_CODES
            )
            explicit_transient = (
                has_error
                and transient_status
                and code in RETRYABLE_CODES
                and "choices" not in payload
                and "usage" not in payload
            )
            state = "uncertain"
            if explicit_transient:
                state = "retryable_rejection"
            elif (
                response.status_code in _PERMANENT_CODES or code in _PERMANENT_CODES
            ) and not (
                isinstance(payload, dict) and payload.keys() & {"choices", "usage"}
            ):
                # An error that carries output or usage may still be charged.
                state = "permanent_rejection"
            message = f"OpenRouter chat completion failed: HTTP {response.status_code}"
            if has_error:
                message += f"; provider_code={code or 'unknown'}"
            raise OpenRouterError(
                message,
                retryable=explicit_transient,
                request_state=state,
                http_status=response.status_code,
                provider_code=code,
            )
        if not isinstance(payload, dict):
            raise OpenRouterError(
                f"OpenRouter response was not a JSON object (HTTP {response.status_code})",
                http_status=response.status_code,
            )
        try:
            return self._extract_text(payload)
        except OpenRouterOutputLimitExceeded as exc:
            raise OpenRouterOutputLimitExceeded(
                f"{exc} (HTTP {response.status_code})",
                http_status=response.status_code,
                request_state="permanent_rejection",
            ) from None
        except OpenRouterError as exc:
            raise OpenRouterError(
                f"{exc} (HTTP {response.status_code})",
                http_status=response.status_code,
                request_state=exc.request_state,
            ) from None

    def _extract_text(self, payload: dict[str, Any]) -> str:
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise OpenRouterError(
                "OpenRouter response did not include choices", retryable=True
            )

        refusal_reason = _policy_refusal_stop_reason(payload)
        if refusal_reason is not None:
            raise OpenRouterError(
                f"OpenRouter response refused by policy stop reason: {refusal_reason}",
                retryable=False,
                request_state="permanent_rejection",
            )

        # HTTP 200 only confirms transport success. Reject partial output before
        # reading it, even when another choice contains a complete response.
        if any(
            isinstance(choice, dict) and choice.get("finish_reason") == "length"
            for choice in choices
        ):
            raise OpenRouterOutputLimitExceeded(
                "OpenRouter response reached the output token limit"
            )

        text_parts: list[str] = []
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message")
            if isinstance(message, dict):
                content = message.get("content")
                if isinstance(content, str) and content.strip():
                    text_parts.append(content)

        if text_parts:
            return "\n".join(text_parts)

        raise OpenRouterError("OpenRouter response did not include text output")
