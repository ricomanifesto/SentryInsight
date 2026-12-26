"""Exercise the diagnostic export with inert Reporting fields and no generation."""

import sys

import pytest

from scripts.export_failure_receipt import format_attempts_summary, main
from src.core.failure_classifier import classify_failure
from src.core.failure_receipt import make_receipt, write_receipt
from src.core.report_repair import attempt_record
from src.core.reporting import ReportingSource
from src.core.reviewed_report import (
    ReportingSelectionError,
    _prepare_reporting_selection,
)
from src.core.source_review import SourceReviewPlan
from src.core.validation_diagnostics import validation_diagnostic

KEY = "source-000000000001"
FIELD = f"- **Reporting**: {KEY}\n"
HEADER = "## Active Exploitation Details\n### Placeholder\n"


def select(fields):
    return _prepare_reporting_selection(
        HEADER + fields,
        SourceReviewPlan(
            catalog={
                KEY: ReportingSource(
                    KEY, "Placeholder", "Test", "https://example.invalid"
                )
            },
            packet={"sources": [{"key": KEY, "state": "eligible"}]},
        ),
    )


def test_one_field_still_requires_an_eligible_identity():
    assert select(FIELD)[1] == [KEY]
    with pytest.raises(ReportingSelectionError) as rejected:
        select("- **Reporting**: source-000000000002\n")
    assert rejected.value.code == "unknown_reporting_source"


@pytest.mark.parametrize("count", [0, 2])
def test_failed_attempt_export_preserves_outcome(count, tmp_path, monkeypatch):
    with pytest.raises(ReportingSelectionError) as rejected:
        select(FIELD * count)
    error = rejected.value
    assert error.code == "invalid_reporting_field_count"
    attempt = attempt_record(
        attempt=1,
        kind="original",
        classified=classify_failure(error=error),
        outcome="rejected",
    )
    receipt = make_receipt(
        {
            "status": "failed",
            "failure_diagnostic": validation_diagnostic("reporting_identity", error),
            "repair_attempts": [attempt],
        },
        request={"state": "response_received", "attempts": 1, "limit": 3},
        environ={},
    )
    source = tmp_path / "source.json"
    output = tmp_path / "outcome.json"
    summary = tmp_path / "summary.md"
    write_receipt(source, receipt)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(
        sys, "argv", ["export", "--source", str(source), "--output", str(output)]
    )
    assert main() == 0
    assert output.read_bytes() == source.read_bytes()
    markdown = summary.read_text()
    assert (
        "`fail_fast` | `invalid_reporting_field_count` | 1 | `Reporting` | `rejected`"
        in markdown
    )
    assert "Status: `failed`" in markdown
    assert "Stage: `reporting_identity`" in markdown
    assert "Report generated: `false`" in markdown
    assert "Recorded request state: `response_received`" in markdown
    assert KEY not in markdown


@pytest.mark.parametrize(
    "state", ["reserved", "uncertain", "permanent_rejection", "CANARY"]
)
def test_failed_generation_does_not_infer_request_completion(state):
    receipt = make_receipt(
        {
            "status": "failed",
            "repair_attempts": [
                {"attempt": 1, "kind": "original", "outcome": "rejected"}
            ],
        },
        environ={},
    )
    receipt["request"]["state"] = state
    receipt["report_generated"] = "CANARY"
    markdown = format_attempts_summary(receipt)
    expected = "uncertain" if state == "CANARY" else state
    assert f"Recorded request state: `{expected}`" in markdown
    assert "does not authorize a retry" in markdown
    assert "response_received" not in markdown
    assert "CANARY" not in markdown
