#!/usr/bin/env python3
"""Resolve the admission outcome for a finished report-generation run."""

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.failure_receipt import resolve_generation_outcome


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--generate-outcome", required=True)
    parser.add_argument("--published", default="")
    parser.add_argument("--report-generated", default="")
    parser.add_argument("--review-delivered", default="")
    parser.add_argument("--receipt-path", type=Path, default=None)
    parser.add_argument("--receipt-exported", default="")
    parser.add_argument("--admission-key", default=None)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--run-attempt", default=None)
    parser.add_argument("--source-revision", default=None)
    options = parser.parse_args()
    outcome = resolve_generation_outcome(
        generate_outcome=options.generate_outcome,
        published=options.published,
        report_generated=options.report_generated,
        review_delivered=options.review_delivered,
        receipt_path=options.receipt_path,
        receipt_exported=options.receipt_exported,
        admission_key=options.admission_key,
        run_id=options.run_id,
        run_attempt=options.run_attempt,
        source_revision=options.source_revision,
    )
    print(outcome)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
