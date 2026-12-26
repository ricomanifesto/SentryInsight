#!/usr/bin/env python3
"""Export a validated private receipt, never arbitrary logs or model output."""

import argparse
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.failure_receipt import (
    STATUSES,
    read_receipt,
    sanitize_request,
    write_receipt,
)
from src.core import exploitation_triage
from src.core.validation_diagnostics import sanitize_diagnostic

_RETRY_ACTIONS = frozenset(
    {
        "reconcile",
        "stop",
        "repair_required",
        "review_required",
        "retry_after",
        "recover_publication",
    }
)
_RETRY_REASONS = frozenset(
    {
        "request_outcome_unknown",
        "response_received",
        "permanent_rejection",
        "retry_after_exceeds_budget",
        "attempt_budget_exhausted",
        "transient_rejection",
        "run_not_terminal",
        "source_review_required",
        "unclassified_failure",
        "publication_failed",
        "validation_or_configuration_failed",
        "run_completed",
    }
)


def _format_outcome_summary(receipt: dict) -> str:
    """Format bounded failure diagnostics for the GitHub step summary."""
    raw_diagnostic = receipt.get("diagnostic")
    raw_status = receipt.get("status")
    if not isinstance(raw_diagnostic, dict) and raw_status != "failed":
        return ""
    status = (
        raw_status
        if type(raw_status) is str and raw_status in STATUSES
        else "uncertain"
    )
    diagnostic = sanitize_diagnostic(
        dict(raw_diagnostic) if isinstance(raw_diagnostic, dict) else None
    )
    codes = ", ".join(f"`{code}`" for code in diagnostic["codes"])
    lines = [
        "### Generation Outcome",
        "",
        f"- Status: `{status}`",
        f"- Stage: `{diagnostic['stage']}`",
        f"- Codes: {codes}",
    ]
    if status == "failed" and receipt.get("attempts"):
        generated = receipt.get("report_generated")
        if type(generated) is bool:
            lines.append(f"- Report generated: `{str(generated).lower()}`")
        request = sanitize_request(receipt.get("request"))
        lines.append(f"- Recorded request state: `{request['state']}`")
        # Keep pre-attempt retry advice separate from the rejection table.
        lines.append("- This diagnostic does not authorize a retry.")
        return "\n".join(lines) + "\n"
    retry = receipt.get("retry")
    if isinstance(retry, dict):
        raw_action = retry.get("action")
        raw_reason = retry.get("reason")
        action = (
            raw_action
            if type(raw_action) is str and raw_action in _RETRY_ACTIONS
            else None
        )
        reason = (
            raw_reason
            if type(raw_reason) is str and raw_reason in _RETRY_REASONS
            else None
        )
        if action and reason:
            lines.append(f"- Action: `{action}` (`{reason}`)")
        elif action:
            lines.append(f"- Action: `{action}`")
    return "\n".join(lines) + "\n"


def format_attempts_summary(receipt: dict) -> str:
    """Format bounded attempt and degradation lines for the GitHub step summary."""
    attempts = receipt.get("attempts") or []
    dropped = receipt.get("dropped_findings") or []
    if not attempts and not dropped:
        return _format_outcome_summary(receipt)
    lines = []
    if attempts and receipt.get("status") == "failed":
        lines.append(_format_outcome_summary(receipt))
    lines.extend(["### Generation Attempts", ""])
    if attempts:
        lines.extend(
            [
                "| Attempt | Kind | Class | Rule | Finding | Field | Outcome |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for item in attempts:
            lines.append(
                f"| {item['attempt']} | `{item['kind']}` | "
                f"`{item['failure_class'] or '-'}` | `{item['rule'] or '-'}` | "
                f"{item['finding_index'] if item['finding_index'] is not None else '-'} | "
                f"`{item['field'] or '-'}` | `{item['outcome']}` |"
            )
    if dropped:
        lines.extend(["", "#### Degraded Findings Omitted", ""])
        for entry in dropped:
            field_part = f" on `{entry['field']}`" if entry.get("field") else ""
            lines.append(
                f"- Finding #{entry['finding_index']}: `{entry['rule']}`{field_part} "
                f"after {entry['repair_attempts']} repair attempt(s)"
            )
    return "\n".join(lines) + "\n"


def append_step_summary(receipt: dict) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    markdown = format_attempts_summary(receipt)
    if not markdown:
        return
    target = Path(summary_path)
    if target.is_symlink():
        return
    with target.open("a", encoding="utf-8") as stream:
        stream.write("\n" + markdown)


def export_triage(source: Path, output: Path) -> None:
    """Copy a validated triage receipt; an absent receipt means triage was off."""
    if not source.exists() and not source.is_symlink():
        return
    try:
        if output.exists() or output.is_symlink():
            raise ValueError()
        exploitation_triage.write_receipt(
            output, exploitation_triage.read_receipt(source)
        )
    except Exception:
        print("Triage receipt export refused; no triage artifact produced.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "output"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--triage-source", type=Path)
    parser.add_argument("--triage-output", type=Path)
    options = parser.parse_args()
    if (options.triage_source is None) != (options.triage_output is None):
        parser.error("--triage-source and --triage-output are used together")
    try:
        if options.output.exists() or options.output.is_symlink():
            raise ValueError()
        receipt = read_receipt(options.source)
        write_receipt(options.output, receipt)
        append_step_summary(receipt)
    except Exception:
        print("Failure receipt export refused; no diagnostic artifact produced.")
        return 1
    if options.triage_source is not None:
        export_triage(options.triage_source, options.triage_output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
