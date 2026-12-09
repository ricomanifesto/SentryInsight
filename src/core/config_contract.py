"""Key contract validator for SentryInsight's config/config.json."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

REQUIRED_TOP_LEVEL_KEYS = frozenset({"feed_url", "output_path", "analysis"})
ALLOWED_TOP_LEVEL_KEYS = REQUIRED_TOP_LEVEL_KEYS | frozenset(
    {
        "digest_bundle_url",
        "cve_signals_url",
        "rss",
        "reports_dir",
        "before_date",
    }
)
ALLOWED_RSS_KEYS = frozenset({"feed_url", "digest_bundle_url", "cve_signals_url"})
ALLOWED_ANALYSIS_KEYS = frozenset(
    {
        "model",
        "grounding",
        "min_findings",
        "max_tokens",
        "max_input_tokens",
        "reasoning_max_tokens",
        "triage",
        "prior_coverage",
        "reports_dir",
        "before_date",
    }
)
ALLOWED_TRIAGE_KEYS = frozenset({"mode", "min_probability", "timeout_seconds"})


def _unknown_key_errors(
    section_name: str,
    mapping: Mapping[str, Any],
    allowed_keys: frozenset[str],
) -> list[str]:
    unknown = sorted(str(key) for key in mapping if key not in allowed_keys)
    return [f"Unknown config key in '{section_name}': {key}" for key in unknown]


def validate_config_contract(config: Mapping[str, Any]) -> list[str]:
    """Return a list of contract violation messages for a loaded JSON config."""
    if not isinstance(config, Mapping):
        return ["Configuration root must be a JSON object"]

    errors: list[str] = []

    for key in sorted(REQUIRED_TOP_LEVEL_KEYS):
        if key not in config:
            errors.append(f"Missing required top-level config key: {key}")

    for key in sorted(str(k) for k in config if k not in ALLOWED_TOP_LEVEL_KEYS):
        errors.append(f"Unknown top-level config key: {key}")

    if "rss" in config and config["rss"] is not None:
        rss = config["rss"]
        if not isinstance(rss, Mapping):
            errors.append("Config section 'rss' must be a JSON object")
        else:
            errors.extend(_unknown_key_errors("rss", rss, ALLOWED_RSS_KEYS))

    if "analysis" in config:
        analysis = config["analysis"]
        if not isinstance(analysis, Mapping):
            errors.append("Config section 'analysis' must be a JSON object")
        else:
            errors.extend(
                _unknown_key_errors("analysis", analysis, ALLOWED_ANALYSIS_KEYS)
            )
            if "triage" in analysis and analysis["triage"] is not None:
                triage = analysis["triage"]
                if not isinstance(triage, Mapping):
                    errors.append(
                        "Config section 'analysis.triage' must be a JSON object"
                    )
                else:
                    errors.extend(
                        _unknown_key_errors(
                            "analysis.triage", triage, ALLOWED_TRIAGE_KEYS
                        )
                    )

    return errors
