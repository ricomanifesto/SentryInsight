"""Fixed pricing and billing checks for the one paid report backup."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from .model_config import DEFAULT_FALLBACK_MODEL

BACKUP_MODEL = DEFAULT_FALLBACK_MODEL.removeprefix("openrouter/")
INPUT_LIMIT = 1_048_576
OUTPUT_LIMIT = 131_072
PROMPT_RATE = Decimal("0.15")
COMPLETION_RATE = Decimal("0.60")
REQUEST_CAP = Decimal("0.24")


def _ceiling(prompt: int, completion: int) -> Decimal:
    return (prompt * PROMPT_RATE + completion * COMPLETION_RATE) / 1_000_000


def reserve_backup(max_tokens: int) -> dict[str, Any]:
    """Bind the full input allowance and requested output to the attempt digest."""
    if type(max_tokens) is not int or not 0 < max_tokens <= OUTPUT_LIMIT:
        raise ValueError("Invalid paid backup output limit")
    reserved = _ceiling(INPUT_LIMIT, max_tokens)
    if reserved > REQUEST_CAP:
        raise ValueError("Paid backup exceeds the report budget")
    return {
        "reserved_usd": str(reserved),
        "cap_usd": str(REQUEST_CAP),
        "input_limit": INPUT_LIMIT,
        "provider": {
            "only": ["digitalocean"],
            "allow_fallbacks": False,
            "require_parameters": True,
            "data_collection": "deny",
            "zdr": True,
            "max_price": {
                "prompt": float(PROMPT_RATE),
                "completion": float(COMPLETION_RATE),
                "image": 0,
                "request": 0,
            },
        },
    }


def _valid_cost(value: Any, limit: Decimal) -> bool:
    # JSON fractions are parsed as Decimal before any rounding for diagnostics.
    return (
        type(value) in (int, Decimal)
        and Decimal(value).is_finite()
        and 0 <= value <= limit
    )


def _valid_details(details: Any, limits: dict[str, int]) -> bool:
    return isinstance(details, dict) and all(
        type(count) is int and 0 <= count <= limits.get(key, 0)
        for key, count in details.items()
    )


def valid_backup_usage(body: dict[str, Any], max_tokens: int) -> bool:
    usage = body.get("usage")
    if (
        body.get("provider") not in ("DigitalOcean", "digitalocean")
        or body.get("is_byok", False) is not False
        or not isinstance(usage, dict)
        or usage.get("is_byok") is not False
        or not usage.keys()
        <= {
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "cost",
            "is_byok",
            "prompt_tokens_details",
            "completion_tokens_details",
            "cost_details",
            "server_tool_use",
            "server_tool_cost",
        }
    ):
        return False
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    total = usage.get("total_tokens")
    if not (
        type(prompt) is int
        and 0 < prompt <= INPUT_LIMIT
        and type(completion) is int
        and 0 < completion <= max_tokens
        and type(total) is int
        and total == prompt + completion
        and _valid_cost(
            usage.get("cost"), min(REQUEST_CAP, _ceiling(prompt, completion))
        )
        and _valid_details(
            usage.get("prompt_tokens_details", {}), {"cached_tokens": prompt}
        )
        and _valid_details(
            usage.get("completion_tokens_details", {}), {"reasoning_tokens": completion}
        )
        and _valid_details(usage.get("server_tool_use", {}), {})
        and (
            usage.get("server_tool_cost") is None
            or _valid_cost(usage["server_tool_cost"], Decimal(0))
        )
    ):
        return False
    details = usage.get("cost_details", {})
    # Upstream costs can be null for a request billed directly by OpenRouter.
    limits = {
        "upstream_inference_cost": _ceiling(prompt, completion),
        "upstream_inference_prompt_cost": _ceiling(prompt, 0),
        "upstream_inference_completions_cost": _ceiling(0, completion),
        "server_tool_cost": Decimal(0),
    }
    if not isinstance(details, dict) or any(
        key not in limits or (value is not None and not _valid_cost(value, limits[key]))
        for key, value in details.items()
    ):
        return False
    upstream = details.get("upstream_inference_cost")
    input_cost = details.get("upstream_inference_prompt_cost")
    output_cost = details.get("upstream_inference_completions_cost")
    # The reported components describe upstream cost, not extra charges.
    if upstream is None:
        return True
    if input_cost is None or output_cost is None:
        return (input_cost or 0) + (output_cost or 0) <= upstream
    return abs(input_cost + output_cost - upstream) <= Decimal("1e-12")
