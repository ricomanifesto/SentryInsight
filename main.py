"""Run the SentryInsight exploitation-report workflow."""

import asyncio
from collections.abc import Mapping
import json
import logging
import os
from pathlib import Path
from typing import Any

# Initialize environment variables
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from src.core.config_contract import validate_config_contract
from src.core.observability import configure_observability
from src.core.workflow import run_exploitation_analysis
from src.core.review_delivery import write_run_outcome
from src.control_plane.run_snapshot import write_run_snapshot
from src.core.failure_receipt import (
    ENV_PATH,
    make_receipt,
    write_receipt,
    finish_receipt,
)

logger = logging.getLogger(__name__)
DEFAULT_CONFIG_PATH = Path("config/config.json")


def load_validated_config(
    config_path: Path | str = DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Load the JSON config file and fail closed on key-contract violations."""
    path = Path(config_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError(f"Invalid configuration in {path}: root must be a JSON object")
    errors = validate_config_contract(raw)
    if errors:
        raise ValueError(f"Invalid configuration in {path}: {'; '.join(errors)}")
    return dict(raw)


def configure_logging():
    """Configure logging when the executable entrypoint runs."""
    root_logger = logging.getLogger()
    if root_logger.handlers:
        return

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[
            logging.FileHandler("exploitation-analysis.log"),
            logging.StreamHandler(),
        ],
    )


async def main(config_path: Path | str | None = None):
    """Main function to run the LangGraph workflow."""
    configure_logging()
    configure_observability()
    logger.info("Starting SentryInsight exploitation report generation")

    result = None
    diagnostic_path = Path(os.environ.get(ENV_PATH, ".sentryinsight-failure.json"))
    write_receipt(diagnostic_path, make_receipt(None, started=True))
    # A fixed failure receipt exists even if execution stops before a valid plan.
    write_run_outcome(None, Path("."))
    try:
        if (
            os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("SENTRYINSIGHT_ATTEMPT_STORE") != "admission"
        ):
            result = {
                "status": "failed",
                "failure": {
                    "stage": "analysis",
                    "codes": ["request_budget_unresolved"],
                },
            }
            raise SystemExit(1)
        if config_path is not None:
            load_validated_config(config_path)
        elif DEFAULT_CONFIG_PATH.exists():
            load_validated_config(DEFAULT_CONFIG_PATH)
        result = await run_exploitation_analysis()

        if not result or result.get("status") == "failed":
            logger.error("Errors occurred during analysis")
            raise SystemExit(1)
        else:
            logger.info("Analysis completed successfully")

    except Exception as e:
        logger.error(f"Error in main function: {e}")
        raise SystemExit(1)
    finally:
        finish_receipt(diagnostic_path, result)
        # Run-local source snapshot for the history projection; written only
        # when configured, and never changes the run.
        write_run_snapshot(result)
        root = Path(
            (result or {}).get("config", {}).get("output_path", "index.md")
        ).parent
        outcome = write_run_outcome(result, root)
        if output_path := os.getenv("GITHUB_OUTPUT"):
            with open(output_path, "a") as stream:
                stream.write(
                    "report_generated="
                    + str(outcome["report_generated"]).lower()
                    + "\n"
                )


if __name__ == "__main__":
    asyncio.run(main())
