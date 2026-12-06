"""Structured model routing and fallback provenance."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any


class ModelRoutePurpose(str, Enum):
    """Intended role of a model invocation."""

    GENERATION = "generation"
    TRIAGE = "triage"
    VERIFICATION = "verification"
    ANALYSIS = "analysis"


class ModelRouteAttemptOutcome(str, Enum):
    """Bounded outcome for a single model route attempt."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"


def _clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = str(value).strip()
    return stripped or None


def _unique_strings(values: Sequence[str | None]) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for value in values:
        cleaned = _clean_text(value)
        if cleaned is not None:
            seen.setdefault(cleaned, None)
    return tuple(seen)


def _coerce_purpose(value: ModelRoutePurpose | str) -> ModelRoutePurpose:
    if isinstance(value, ModelRoutePurpose):
        return value
    return ModelRoutePurpose(str(value))


def _coerce_outcome(value: ModelRouteAttemptOutcome | str) -> ModelRouteAttemptOutcome:
    if isinstance(value, ModelRouteAttemptOutcome):
        return value
    return ModelRouteAttemptOutcome(str(value))


@dataclass(frozen=True)
class ModelRouteObservation:
    """One successful model response observation."""

    requested_model: str
    selected_model: str
    actual_model: str | None = None
    provider: str | None = None
    purpose: ModelRoutePurpose = ModelRoutePurpose.GENERATION

    def __post_init__(self) -> None:
        object.__setattr__(self, "purpose", _coerce_purpose(self.purpose))

    def to_attempt(self) -> ModelRouteAttemptObservation:
        return ModelRouteAttemptObservation(
            requested_model=self.requested_model,
            selected_model=self.selected_model,
            actual_model=self.actual_model,
            provider=self.provider,
            outcome=ModelRouteAttemptOutcome.SUCCEEDED,
            error_code=None,
            retryable=False,
            purpose=self.purpose,
        )


@dataclass(frozen=True)
class ModelRouteAttemptObservation:
    """One recorded model routing attempt (succeeded or failed)."""

    requested_model: str
    selected_model: str | None = None
    actual_model: str | None = None
    provider: str | None = None
    outcome: ModelRouteAttemptOutcome = ModelRouteAttemptOutcome.SUCCEEDED
    error_code: str | None = None
    retryable: bool = False
    purpose: ModelRoutePurpose = ModelRoutePurpose.GENERATION

    def __post_init__(self) -> None:
        object.__setattr__(self, "outcome", _coerce_outcome(self.outcome))
        object.__setattr__(self, "purpose", _coerce_purpose(self.purpose))

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_model": self.requested_model,
            "selected_model": self.selected_model,
            "actual_model": self.actual_model,
            "provider": self.provider,
            "outcome": self.outcome.value,
            "error_code": self.error_code,
            "retryable": bool(self.retryable),
        }


@dataclass(frozen=True)
class ModelRouteProvenance:
    """Aggregated route and fallback summary for one logical model call."""

    requested_models: tuple[str, ...]
    requested_providers: tuple[str, ...]
    selected_models: tuple[str, ...]
    actual_models: tuple[str, ...]
    providers: tuple[str, ...]
    used_fallback: bool
    request_count: int
    attempts: tuple[ModelRouteAttemptObservation, ...]
    purpose: ModelRoutePurpose = ModelRoutePurpose.GENERATION

    @classmethod
    def summarize(
        cls,
        *,
        requested_models: Sequence[str],
        requested_providers: Sequence[str] = (),
        attempts: Sequence[ModelRouteAttemptObservation | ModelRouteObservation] = (),
        purpose: ModelRoutePurpose | str = ModelRoutePurpose.GENERATION,
    ) -> ModelRouteProvenance:
        coerced_purpose = _coerce_purpose(purpose)
        norm_requested_models = _unique_strings(requested_models)
        norm_requested_providers = _unique_strings(requested_providers)

        normalized_attempts = tuple(
            item.to_attempt() if isinstance(item, ModelRouteObservation) else item
            for item in attempts
        )
        succeeded = [
            attempt
            for attempt in normalized_attempts
            if attempt.outcome == ModelRouteAttemptOutcome.SUCCEEDED
        ]

        selected_models = _unique_strings(
            [attempt.selected_model for attempt in succeeded]
        )
        actual_models = _unique_strings([attempt.actual_model for attempt in succeeded])
        providers = _unique_strings([attempt.provider for attempt in succeeded])
        request_count = len(succeeded)

        primary_model = norm_requested_models[0] if norm_requested_models else None
        primary_provider = (
            norm_requested_providers[0] if norm_requested_providers else None
        )
        used_fallback = False
        for attempt in succeeded:
            if (
                attempt.selected_model is not None
                and attempt.selected_model != attempt.requested_model
            ):
                used_fallback = True
                break
            if (
                primary_model is not None
                and attempt.selected_model is not None
                and attempt.selected_model != primary_model
            ):
                used_fallback = True
                break
            if (
                primary_provider is not None
                and attempt.provider is not None
                and attempt.provider != primary_provider
            ):
                used_fallback = True
                break

        return cls(
            requested_models=norm_requested_models,
            requested_providers=norm_requested_providers,
            selected_models=selected_models,
            actual_models=actual_models,
            providers=providers,
            used_fallback=used_fallback,
            request_count=request_count,
            attempts=normalized_attempts,
            purpose=coerced_purpose,
        )

    def generation_fallback_state(self) -> str:
        """Return a bounded classification of the resolved generation route."""
        if self.request_count == 0:
            return "unavailable" if self.attempts else "not_attempted"
        if self.used_fallback:
            return "fallback"
        return "primary"

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_models": list(self.requested_models),
            "requested_providers": list(self.requested_providers),
            "selected_models": list(self.selected_models),
            "actual_models": list(self.actual_models),
            "providers": list(self.providers),
            "used_fallback": self.used_fallback,
            "request_count": self.request_count,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
        }
