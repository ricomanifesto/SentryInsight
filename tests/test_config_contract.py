"""Contract tests for config/config.json key allowlist enforcement."""

from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
import sys
import types
from unittest.mock import patch

import pytest

from src.core.config_contract import validate_config_contract

ROOT = Path(__file__).resolve().parents[1]


def canonical_config() -> dict:
    return {
        "feed_url": "https://sentrydigest.ricomanifesto.com/feed.xml",
        "output_path": "index.md",
        "analysis": {
            "model": "openrouter/nvidia/nemotron-3.5-super-vl:free",
            "grounding": "advisory",
            "min_findings": 1,
            "max_tokens": 96000,
            "max_input_tokens": 200000,
            "triage": {
                "mode": "enabled",
                "min_probability": 0.95,
                "timeout_seconds": 8,
            },
        },
    }


def _import_main_with_stub_workflow(events: list[str] | None = None):
    sys.modules.pop("main", None)
    recorded = [] if events is None else events

    workflow_module = types.ModuleType("src.core.workflow")

    async def run_exploitation_analysis():
        recorded.append("workflow")
        return {"status": "completed"}

    workflow_module.run_exploitation_analysis = run_exploitation_analysis  # type: ignore[attr-defined]

    observability_module = types.ModuleType("src.core.observability")
    observability_module.configure_observability = lambda: recorded.append(  # type: ignore[attr-defined]
        "observability"
    )

    with patch.dict(
        sys.modules,
        {
            "src.core.observability": observability_module,
            "src.core.workflow": workflow_module,
        },
    ):
        return importlib.import_module("main")


def test_accepts_canonical_config_and_optional_supported_keys():
    assert validate_config_contract(canonical_config()) == []

    with_optionals = canonical_config()
    with_optionals["digest_bundle_url"] = (
        "https://sentrydigest.ricomanifesto.com/digest-bundle.json"
    )
    with_optionals["cve_signals_url"] = (
        "https://sentrydigest.ricomanifesto.com/cve-signals.json"
    )
    with_optionals["rss"] = {
        "feed_url": "https://sentrydigest.ricomanifesto.com/feed.xml",
        "digest_bundle_url": "https://sentrydigest.ricomanifesto.com/digest-bundle.json",
        "cve_signals_url": "https://sentrydigest.ricomanifesto.com/cve-signals.json",
    }
    with_optionals["reports_dir"] = "reports"
    with_optionals["before_date"] = "2026-11-22"
    with_optionals["analysis"]["reasoning_max_tokens"] = 16000
    with_optionals["analysis"]["prior_coverage"] = False
    with_optionals["analysis"]["reports_dir"] = "reports"
    with_optionals["analysis"]["before_date"] = "2026-11-22"

    assert validate_config_contract(with_optionals) == []


@pytest.mark.parametrize(
    ("dead_key", "dead_value"),
    [
        (
            "report",
            {"include_date": True, "include_source_links": True, "format": "markdown"},
        ),
        (
            "fetch",
            {"timeout": 30, "max_retries": 3, "content_extraction": "full"},
        ),
        ("logging", {"level": "INFO", "file": "sentry_digest.log"}),
        ("unknown_top_level", True),
    ],
)
def test_rejects_unknown_top_level_keys(dead_key, dead_value):
    config = canonical_config()
    config[dead_key] = dead_value

    errors = validate_config_contract(config)

    assert errors
    assert any(dead_key in error for error in errors)


def test_rejects_unknown_rss_keys():
    config = canonical_config()
    config["rss"] = {
        "feed_url": "https://sentrydigest.ricomanifesto.com/feed.xml",
        "unknown_rss_key": "value",
    }

    errors = validate_config_contract(config)

    assert errors
    assert any("unknown_rss_key" in error for error in errors)


@pytest.mark.parametrize(
    ("dead_key", "dead_value"),
    [
        ("temperature", 1),
        ("analysis_focus", ["zero-day vulnerabilities"]),
        ("unknown_analysis_key", 123),
    ],
)
def test_rejects_unknown_analysis_keys(dead_key, dead_value):
    config = canonical_config()
    config["analysis"][dead_key] = dead_value

    errors = validate_config_contract(config)

    assert errors
    assert any(dead_key in error for error in errors)


def test_rejects_unknown_triage_keys():
    config = canonical_config()
    config["analysis"]["triage"]["unknown_triage_key"] = "value"

    errors = validate_config_contract(config)

    assert errors
    assert any("unknown_triage_key" in error for error in errors)


def test_rejects_missing_required_keys_and_non_mapping_sections():
    missing_errors = validate_config_contract({})
    assert missing_errors
    assert any("feed_url" in error for error in missing_errors)
    assert any("output_path" in error for error in missing_errors)
    assert any("analysis" in error for error in missing_errors)

    bad_sections = canonical_config()
    bad_sections["rss"] = "not-a-mapping"
    bad_sections["analysis"] = "not-a-mapping"
    section_errors = validate_config_contract(bad_sections)
    assert any("rss" in error for error in section_errors)
    assert any("analysis" in error for error in section_errors)

    bad_triage = canonical_config()
    bad_triage["analysis"]["triage"] = "enabled"
    triage_errors = validate_config_contract(bad_triage)
    assert any("analysis.triage" in error for error in triage_errors)


def test_shipped_config_json_satisfies_contract():
    raw = (ROOT / "config/config.json").read_text(encoding="utf-8")
    assert raw.endswith("\n") and not raw.endswith("\n\n")
    config = json.loads(raw)
    assert validate_config_contract(config) == []


def test_main_load_validated_config_rejects_dead_keys(tmp_path):
    main_module = _import_main_with_stub_workflow()
    bad_config = canonical_config()
    bad_config["analysis"]["temperature"] = 1
    bad_config["logging"] = {"level": "INFO", "file": "sentry_digest.log"}

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(bad_config, indent=4) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="temperature"):
        main_module.load_validated_config(config_file)


def test_main_entrypoint_fails_closed_before_workflow_on_invalid_config(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    bad_config = canonical_config()
    bad_config["fetch"] = {"timeout": 30}
    (config_dir / "config.json").write_text(
        json.dumps(bad_config, indent=4) + "\n", encoding="utf-8"
    )

    events: list[str] = []
    main_module = _import_main_with_stub_workflow(events=events)

    with pytest.raises(SystemExit) as exc_info:
        asyncio.run(main_module.main())

    assert exc_info.value.code == 1
    assert "workflow" not in events


def test_main_entrypoint_runs_workflow_when_config_is_valid(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(
        json.dumps(canonical_config(), indent=4) + "\n", encoding="utf-8"
    )

    events: list[str] = []
    main_module = _import_main_with_stub_workflow(events=events)

    asyncio.run(main_module.main())

    assert events == ["observability", "workflow"]
