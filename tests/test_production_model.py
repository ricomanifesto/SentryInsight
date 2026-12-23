"""One production model: the workflow default, config and code default agree.

The generation workflow's SENTRYINSIGHT_MODEL default overrides the config
file, so a model change must move all three together.
"""

import json
import re
from pathlib import Path

from src.core.model_config import DEFAULT_MODEL

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION_MODEL = "openrouter/nvidia/nemotron-3.5-super-vl:free"


def test_production_model_is_the_healthy_free_route():
    assert DEFAULT_MODEL == PRODUCTION_MODEL
    assert PRODUCTION_MODEL.endswith(":free")


def test_config_and_workflow_default_match_the_code_default():
    config = json.loads((ROOT / "config/config.json").read_text())
    assert config["analysis"]["model"] == DEFAULT_MODEL
    workflow = (ROOT / ".github/workflows/generate-report.yml").read_text()
    defaults = re.findall(
        r"vars\.SENTRYINSIGHT_MODEL \|\| '([^']+)'",
        workflow,
    )
    assert len(defaults) == 2  # admission and generation
    assert set(defaults) == {DEFAULT_MODEL}


def admit_step():
    workflow = (ROOT / ".github/workflows/generate-report.yml").read_text()
    start = workflow.index("      - name: Admit generation")
    return workflow[start : workflow.index("\n      - name:", start + 1)]


def test_admission_checks_the_complete_generation_route():
    step = admit_step()
    assert "GENERATION_MODEL: ${{ vars.SENTRYINSIGHT_MODEL ||" in step
    assert (
        "SENTRYINSIGHT_FALLBACK_MODEL: ${{ vars.SENTRYINSIGHT_FALLBACK_MODEL }}" in step
    )
    assert step.index("can_auto_readmit") < step.index("node publication/cli.js admit")
    assert '--readmit "$READMIT"' in step


def test_optional_alternate_is_only_passed_to_admission_and_generation():
    workflow = (ROOT / ".github/workflows/generate-report.yml").read_text()
    generation = workflow.split("      - name: Generate exploitation report", 1)[
        1
    ].split("\n      - name:", 1)[0]
    assert (
        "SENTRYINSIGHT_FALLBACK_MODEL: ${{ vars.SENTRYINSIGHT_FALLBACK_MODEL }}"
        in generation
    )
    assert workflow.count("vars.SENTRYINSIGHT_FALLBACK_MODEL") == 2
