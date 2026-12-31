"""Allowlisted diagnostics and recovery advice, separate from report evidence."""

import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile

from .retry_policy import REQUEST_STATES, is_unprocessed, retry_decision
from .validation_diagnostics import (
    CONTENT_CODES,
    EVIDENCE_CODES,
    SOURCE_CODES,
    UNKNOWN_CODE,
    sanitize_diagnostic,
)

ENV_PATH = "SENTRYINSIGHT_FAILURE_RECEIPT"
# Mirrors the OpenRouter client's allowlist; duplicated to keep this module
# free of provider-client imports.
USAGE_KEYS = (
    "prompt_tokens",
    "cached_tokens",
    "completion_tokens",
    "reasoning_tokens",
    "total_tokens",
    "cost",
)
MAX_BYTES = 8192
STATUSES = frozenset(
    {
        "started",
        "failed",
        "completed",
        "completed_with_review",
        "completed_unchanged",
        "completed_with_warnings",
        "review_required",
        "uncertain",
    }
)
_IDENTITY_FIELDS = {
    "run_id": ("GITHUB_RUN_ID", r"[0-9]{1,20}"),
    "run_attempt": ("GITHUB_RUN_ATTEMPT", r"[0-9]{1,5}"),
    "source_revision": ("GITHUB_SHA", r"[a-f0-9]{40}"),
    "admission_key": (
        "SENTRYINSIGHT_ADMISSION_KEY",
        r"(?:run:[0-9]+|digest:[a-f0-9]{40})",
    ),
}
_RECEIPT_FIELDS = frozenset(
    {
        "schema_version",
        *_IDENTITY_FIELDS,
        "plan_id",
        "status",
        "report_generated",
        "request",
        "diagnostic",
        "retry",
        "attempts",
        "dropped_findings",
    }
)
MAX_ATTEMPT_LINES = 16
MAX_DROPPED_LINES = 8
_ATTEMPT_KINDS = frozenset(
    {"original", "repair_finding", "repair_section", "repair_report", "drop_finding"}
)
_FAILURE_CLASSES = frozenset({"repairable", "transient", "fail_fast"})
_ATTEMPT_OUTCOMES = frozenset(
    {
        "validated",
        "rejected",
        "repaired",
        "splice_rejected",
        "repair_request_failed",
        "budget_refused",
        "dropped_and_validated",
        "dropped_revalidation_failed",
        "blocked_min_findings",
    }
)
_SAFE_RULE_PATTERN = r"[a-z0-9_]{1,64}"
_SAFE_FIELD_PATTERN = r"[A-Za-z0-9 _-]{1,64}"

_VALIDATION_REJECTION_STAGES = frozenset(
    {
        "candidate_structure",
        "source_review",
        "reporting_identity",
        "version_references",
        "finding_evidence",
        "report_content",
        "source_coverage",
        "report_artifact",
        "report_policy",
        "report_validation",
    }
)
# Source-review codes that refuse the answer; the others refuse its input.
CANDIDATE_SOURCE_REJECTION_CODES = frozenset(
    {
        "invalid_reporting_field_count",
        "invalid_reporting_source_syntax",
        "unknown_reporting_source",
        "quarantined_reporting_source",
        "duplicate_reporting_source",
        "quarantined_or_unknown_reporting_source",
        "model_supplied_coverage",
        "invalid_review_candidate",
        "out_of_scope_candidate_cve",
        "review_candidate_missing_findings",
        "invalid_source_coverage",
    }
)
_VALIDATION_REJECTION_CODES = (
    CANDIDATE_SOURCE_REJECTION_CODES
    | EVIDENCE_CODES
    | CONTENT_CODES
    | frozenset(
        {
            "reporting_identity_rejected",
            "artifact_rejected",
            "report_artifact_invalid",
            "insufficient_valid_findings",
        }
    )
)
_CONCLUSIVE_ATTEMPT_OUTCOMES = frozenset(
    {
        "validated",
        "rejected",
        "repaired",
        "splice_rejected",
        "dropped_and_validated",
        "dropped_revalidation_failed",
        "blocked_min_findings",
    }
)
# Outcomes of a repair that got no answer; each line says if it is known unrun.
_UNANSWERED_ATTEMPT_OUTCOMES = frozenset({"repair_request_failed", "budget_refused"})
_REFUSED_REQUEST_CODES = frozenset(
    {
        "analysis_failed",
        "model_provider_unavailable",
        "model_rate_limited",
        "model_auth_rejected",
        "model_request_failed",
    }
)
# Failures that end a run before its first report request.
_UNREQUESTED_CODES = {
    "fetch": frozenset({"feed_url_missing", "feed_fetch_failed"}),
    "source_review": (SOURCE_CODES - CANDIDATE_SOURCE_REJECTION_CODES)
    | {"review_packet_write_failed"},
    "analysis": frozenset({"analysis_failed", "input_budget_exceeded"}),
}


class FailureReceiptError(RuntimeError):
    def __init__(self):
        super().__init__("Failure receipt invalid or unavailable")


def _mapping(value):
    return value if type(value) is dict else {}


def _label(value, pattern):
    if type(value) is str and re.fullmatch(pattern, value):
        return value
    return None


def _integer(value, low, high):
    if type(value) is int and low <= value <= high:
        return value
    return None


def sanitize_request(value: object) -> dict:
    raw = _mapping(value)
    usage = raw.get("usage")
    if type(usage) is dict:
        usage = {
            key: number
            for key in USAGE_KEYS
            if type(number := usage.get(key)) in (int, float)
            and 0 <= number <= 2**63
            and math.isfinite(number)
        }
    else:
        usage = None
    state = raw.get("state")
    if type(state) is not str or state not in REQUEST_STATES:
        state = "uncertain"
    return {
        "state": state,
        "attempts": _integer(raw.get("attempts"), 0, 3),
        "limit": _integer(raw.get("limit"), 1, 3),
        "request_sha256": _label(raw.get("request_sha256"), r"[a-f0-9]{64}"),
        "http_status": _integer(raw.get("http_status"), 100, 599),
        "provider_code": _integer(raw.get("provider_code"), 100, 599),
        "usage": usage,
        "elapsed_seconds": (
            elapsed
            if type(elapsed := raw.get("elapsed_seconds")) in (int, float)
            and math.isfinite(elapsed)
            and 0 <= elapsed <= 86400
            else None
        ),
    }


def decision_for(status, diagnostic, request, report_generated):
    advice = retry_decision(
        request["state"], attempts=request["attempts"], limit=request["limit"]
    )

    def advise(action, reason):
        return {**advice, "action": action, "reason": reason, "delay_seconds": None}

    if status in {"started", "uncertain"}:
        return advise("reconcile", "run_not_terminal")
    if request["state"] in {"reserved", "uncertain", "permanent_rejection"}:
        return advice
    if status == "review_required":
        return advise("review_required", "source_review_required")
    if diagnostic is not None:
        stage = diagnostic["stage"]
        reasons = set(diagnostic["codes"])
        unknown = {
            UNKNOWN_CODE,
            "request_budget_unresolved",
            "analysis_exception",
            "model_request_failed",
        }
        if stage == "unknown_validation_stage" or reasons.intersection(unknown):
            return advise("reconcile", "unclassified_failure")
        if stage == "site_publication":
            return advise("recover_publication", "publication_failed")
        if stage != "analysis" or reasons.intersection(
            {
                "input_budget_exceeded",
                "model_output_limit_exceeded",
                "model_auth_rejected",
            }
        ):
            return advise("repair_required", "validation_or_configuration_failed")
    if status.startswith("completed") or report_generated:
        return advise("stop", "run_completed")
    return advice


def sanitize_attempts(value: object, *, receipt: bool = False) -> list[dict]:
    """Keep only bounded, allowlisted per-attempt receipt lines; never text or secrets.

    Only the receipt keeps ``unprocessed``; run history accepts no extra field.
    """
    if type(value) is not list:
        return []
    sanitized: list[dict] = []
    for raw in value[:MAX_ATTEMPT_LINES]:
        if type(raw) is not dict:
            continue
        attempt = _integer(raw.get("attempt"), 1, MAX_ATTEMPT_LINES)
        kind = raw.get("kind")
        outcome = raw.get("outcome")
        if (
            attempt is None
            or type(kind) is not str
            or kind not in _ATTEMPT_KINDS
            or type(outcome) is not str
            or outcome not in _ATTEMPT_OUTCOMES
        ):
            continue
        failure_class = raw.get("failure_class")
        if type(failure_class) is not str or failure_class not in _FAILURE_CLASSES:
            failure_class = None
        sanitized.append(
            {
                "attempt": attempt,
                "kind": kind,
                "failure_class": failure_class,
                "rule": _label(raw.get("rule"), _SAFE_RULE_PATTERN),
                "finding_index": _integer(raw.get("finding_index"), 1, 1_000_000),
                "field": _label(raw.get("field"), _SAFE_FIELD_PATTERN),
                "outcome": outcome,
                "request_sha256": _label(raw.get("request_sha256"), r"[a-f0-9]{64}"),
                **(
                    {"unprocessed": True}
                    if receipt
                    and raw.get("unprocessed") is True
                    and outcome in _UNANSWERED_ATTEMPT_OUTCOMES
                    else {}
                ),
            }
        )
    return sanitized


def sanitize_dropped_findings(value: object) -> list[dict]:
    """Bounded dropped-finding disclosures: labels and counts, never text.

    Source keys stay in host-owned source coverage, keeping the receipt small.
    """
    if type(value) is not list:
        return []
    sanitized: list[dict] = []
    for raw in value[:MAX_DROPPED_LINES]:
        if type(raw) is not dict:
            continue
        finding_index = _integer(raw.get("finding_index"), 1, 1_000_000)
        rule = _label(raw.get("rule"), _SAFE_RULE_PATTERN)
        repair_attempts = _integer(raw.get("repair_attempts"), 0, 6)
        if finding_index is None or rule is None or repair_attempts is None:
            continue
        sanitized.append(
            {
                "finding_index": finding_index,
                "rule": rule,
                "field": _label(raw.get("field"), _SAFE_FIELD_PATTERN),
                "repair_attempts": repair_attempts,
            }
        )
    return sanitized


def make_receipt(
    state: dict | None, *, request=None, started=False, environ=None
) -> dict:
    state = _mapping(state)
    env = os.environ if environ is None else environ
    status = "started" if started else state.get("status", "uncertain")
    if type(status) is not str or status not in STATUSES:
        status = "uncertain"
    if request is None:
        request = (
            {"state": "not_sent", "attempts": 0, "limit": 3}
            if started
            else _mapping(state.get("analysis_results")).get("request_metadata")
        )
    request = sanitize_request(request)
    failure = state.get("failure_diagnostic", state.get("failure"))
    diagnostic = None
    if failure is not None or status == "failed":
        diagnostic = sanitize_diagnostic(failure)
    generated = state.get("report_generated") is True and status in {
        "completed",
        "completed_with_review",
    }
    identity = {
        field: _label(env.get(env_name), pattern)
        for field, (env_name, pattern) in _IDENTITY_FIELDS.items()
    }
    identity["source_revision"] = _label(
        env.get("SENTRYINSIGHT_SOURCE_REVISION", env.get("GITHUB_SHA")), r"[a-f0-9]{40}"
    )
    attempts = (
        [] if started else sanitize_attempts(state.get("repair_attempts"), receipt=True)
    )
    dropped = (
        [] if started else sanitize_dropped_findings(state.get("dropped_findings"))
    )
    return {
        "schema_version": 1,
        **identity,
        "plan_id": _label(
            _mapping(state.get("source_review_plan")).get("plan_id"), r"[a-f0-9]{64}"
        ),
        "status": status,
        "report_generated": generated,
        "request": request,
        "diagnostic": diagnostic,
        "retry": decision_for(status, diagnostic, request, generated),
        "attempts": attempts,
        "dropped_findings": dropped,
    }


def _encode(value):
    return (json.dumps(value, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def validate_receipt(value) -> dict:
    if type(value) is not dict or set(value) != _RECEIPT_FIELDS:
        raise FailureReceiptError()
    state = {
        "status": value["status"],
        "report_generated": value["report_generated"],
        "source_review_plan": {"plan_id": value["plan_id"]},
        "repair_attempts": value["attempts"],
        "dropped_findings": value["dropped_findings"],
    }
    if value["diagnostic"] is not None:
        state["failure_diagnostic"] = value["diagnostic"]
    env = {env_name: value[field] for field, (env_name, _) in _IDENTITY_FIELDS.items()}
    canonical = make_receipt(state, request=value["request"], environ=env)
    # Encoding distinguishes booleans from integers and refuses nonfinite data.
    if _encode(value) != _encode(canonical):
        raise FailureReceiptError()
    return value


def read_receipt(path: Path) -> dict:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            safe = (
                stat.S_ISREG(info.st_mode)
                and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_size <= MAX_BYTES
            )
            if not safe:
                raise FailureReceiptError()
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise FailureReceiptError()
        return validate_receipt(json.loads(data))
    except (OSError, ValueError, TypeError, KeyError):
        raise FailureReceiptError() from None


def write_receipt(path: Path, value: dict) -> None:
    data = _encode(validate_receipt(value))
    if len(data) > MAX_BYTES or path.is_symlink():
        raise FailureReceiptError()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".failure-receipt-", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def record_request(path: Path, request: dict) -> None:
    receipt = read_receipt(path)
    receipt["request"] = sanitize_request(request)
    receipt["retry"] = decision_for(
        receipt["status"],
        receipt["diagnostic"],
        receipt["request"],
        receipt["report_generated"],
    )
    write_receipt(path, receipt)


def finish_receipt(path: Path, state: dict | None) -> None:
    request = read_receipt(path)["request"]
    if request["attempts"] in (None, 0):
        analysis = _mapping(_mapping(state).get("analysis_results"))
        request = analysis.get("request_metadata", request)
    write_receipt(path, make_receipt(state, request=request))


def _answer_was_rejected(receipt: dict) -> bool:
    """The model answered and validation refused the answer."""
    request, retry = receipt["request"], receipt["retry"]
    diagnostic = receipt["diagnostic"]
    return (
        request["state"] == "response_received"
        and type(request["attempts"]) is int
        and request["attempts"] >= 1
        and retry["action"] == "repair_required"
        and retry["reason"] == "validation_or_configuration_failed"
        and diagnostic["stage"] in _VALIDATION_REJECTION_STAGES
        and _VALIDATION_REJECTION_CODES.issuperset(diagnostic["codes"])
    )


def _request_was_refused(receipt: dict) -> bool:
    """The provider refused the report request, or it never left.

    The client sends again only when the outcome of the last send is known, so
    the final state leaves no earlier send in doubt.
    """
    request, diagnostic = receipt["request"], receipt["diagnostic"]
    return (
        type(request["attempts"]) is int
        and request["attempts"] >= 1
        and request["usage"] is None
        and is_unprocessed(
            request["state"],
            http_status=request["http_status"],
            provider_code=request["provider_code"],
        )
        and diagnostic["stage"] == "analysis"
        and _REFUSED_REQUEST_CODES.issuperset(diagnostic["codes"])
    )


def _nothing_was_requested(receipt: dict) -> bool:
    """The run failed before its first report request was reserved."""
    request, diagnostic = receipt["request"], receipt["diagnostic"]
    return (
        request["state"] == "not_sent"
        and type(request["attempts"]) is int
        and request["attempts"] == 0
        and _UNREQUESTED_CODES.get(diagnostic["stage"], frozenset()).issuperset(
            diagnostic["codes"]
        )
    )


def is_conclusive_failure(
    receipt: object,
    *,
    admission_key: str | None = None,
    run_id: str | None = None,
    run_attempt: str | None = None,
    source_revision: str | None = None,
) -> bool:
    """Return True only when a validated receipt accounts for every model request.

    Each request was answered and rejected by validation, refused by the
    provider, or never sent. Uncertain, in-flight, budget, publication and
    unclassified failures return False so the admission ledger remains
    unresolved until recovery or explicit operator readmission.
    """
    try:
        validated = validate_receipt(receipt)
    except FailureReceiptError:
        return False

    for expected, field in (
        (admission_key, "admission_key"),
        (run_id, "run_id"),
        (run_attempt, "run_attempt"),
        (source_revision, "source_revision"),
    ):
        if expected is not None and (not expected or validated[field] != expected):
            return False

    if validated["status"] != "failed" or validated["report_generated"] is not False:
        return False
    diagnostic = validated["diagnostic"]
    if type(diagnostic) is not dict or not diagnostic["codes"]:
        return False
    if not (
        _answer_was_rejected(validated)
        or _request_was_refused(validated)
        or _nothing_was_requested(validated)
    ):
        return False

    attempts = validated["attempts"]
    return len(attempts) < MAX_ATTEMPT_LINES and all(
        attempt["outcome"] in _CONCLUSIVE_ATTEMPT_OUTCOMES
        or attempt.get("unprocessed") is True
        for attempt in attempts
    )


def resolve_generation_outcome(
    *,
    generate_outcome: str,
    published: str = "",
    report_generated: str = "",
    review_delivered: str = "",
    receipt_path: Path | None = None,
    receipt_exported: str = "",
    admission_key: str | None = None,
    run_id: str | None = None,
    run_attempt: str | None = None,
    source_revision: str | None = None,
) -> str:
    """Map workflow step outcomes and a validated receipt to an admission outcome."""
    if generate_outcome == "cancelled":
        return "cancelled"
    if generate_outcome != "success":
        if (
            generate_outcome == "failure"
            and receipt_exported == "success"
            and receipt_path is not None
        ):
            try:
                receipt = read_receipt(receipt_path)
            except FailureReceiptError:
                return "failed"
            if is_conclusive_failure(
                receipt,
                admission_key=admission_key,
                run_id=run_id,
                run_attempt=run_attempt,
                source_revision=source_revision,
            ):
                return "not-published"
        return "failed"
    if published == "true":
        return "published"
    if published == "false":
        return "unchanged"
    if report_generated == "false" and review_delivered == "success":
        return "unchanged"
    return "not-published"
