"""Failure/restart oracles use simulated transport, never an inference endpoint."""

import asyncio
from pathlib import Path
import subprocess

import httpx
import pytest

from src.core.attempt_budget import (
    AdmissionAttemptBudget,
    AttemptBudgetError,
    MemoryAttemptBudget,
)
from src.core.failure_receipt import (
    FailureReceiptError,
    finish_receipt,
    is_conclusive_failure,
    make_receipt,
    read_receipt,
    record_request,
    validate_receipt,
    write_receipt,
)
from src.core.model_config import DEFAULT_MODEL
from src.core.openrouter_client import OpenRouterClient, OpenRouterError
from src.core.opencode_client import parse_model_selection

MODEL = parse_model_selection("openrouter/nvidia/nemotron-3-ultra-550b-a55b:free")
KWARGS = {
    "model": MODEL,
    "system_prompt": "private-system-marker",
    "user_prompt": "private-input-marker",
}


def success():
    return httpx.Response(
        200,
        json={
            "model": MODEL.model_id,
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": "private-answer-marker"},
                }
            ],
        },
    )


def rejection(code=503, **extra):
    return httpx.Response(
        code,
        json={"error": {"code": code, "message": "private-provider-marker"}, **extra},
    )


@pytest.mark.parametrize(
    "response",
    [
        httpx.ReadTimeout("private-read-marker"),
        httpx.WriteTimeout("private-write-marker"),
        httpx.RemoteProtocolError("private-protocol-marker"),
        httpx.Response(200, json={}),
        httpx.Response(503),
        rejection(503, usage={"cost": 0}),
        rejection(503, choices=[]),
    ],
)
def test_uncertain_or_conflicting_response_never_replays(response, caplog):
    calls = []
    budget = MemoryAttemptBudget()

    def handler(request):
        calls.append(request)
        if isinstance(response, Exception):
            raise response
        return response

    client = OpenRouterClient(
        api_key="private-key-marker",
        attempt_budget=budget,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(OpenRouterError):
        asyncio.run(client.generate(**KWARGS))
    restarted = OpenRouterClient(
        api_key="private-key-marker",
        attempt_budget=budget,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(AttemptBudgetError):
        asyncio.run(restarted.generate(**KWARGS))
    assert len(calls) == 1
    assert budget.disposition == "uncertain"
    assert "private-" not in caplog.text


def test_shared_budget_includes_initial_request_and_all_client_retries(monkeypatch):
    calls = []

    async def no_wait(_):
        pass

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    budget = MemoryAttemptBudget()

    def handler(request):
        calls.append(request)
        return rejection()

    client = OpenRouterClient(
        api_key="test", attempt_budget=budget, transport=httpx.MockTransport(handler)
    )
    with pytest.raises(OpenRouterError):
        asyncio.run(client.generate(**KWARGS))
    restarted = OpenRouterClient(
        api_key="test", attempt_budget=budget, transport=httpx.MockTransport(handler)
    )
    with pytest.raises(AttemptBudgetError):
        asyncio.run(restarted.generate(**KWARGS))
    assert len(calls) == 3
    assert client.last_request["attempts"] == 3


@pytest.mark.parametrize("mode", ["reservation", "snapshot", "completion"])
def test_persistence_failure_prevents_or_holds_network_work(mode):
    calls = []

    class BrokenBudget(MemoryAttemptBudget):
        async def reserve(self, request_sha256, limit):
            value = await super().reserve(request_sha256, limit)
            if mode == "reservation":
                raise AttemptBudgetError()
            return value

        async def finish(self, reservation, disposition, **kwargs):
            if mode == "completion":
                raise AttemptBudgetError()
            await super().finish(reservation, disposition, **kwargs)

    def snapshot(_):
        if mode == "snapshot":
            raise FailureReceiptError()

    def handler(request):
        calls.append(request)
        return success()

    budget = BrokenBudget()
    client = OpenRouterClient(
        api_key="test",
        attempt_budget=budget,
        on_request=snapshot,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises((AttemptBudgetError, FailureReceiptError)):
        asyncio.run(client.generate(**KWARGS))
    assert len(calls) == (1 if mode == "completion" else 0)
    assert budget.disposition == "reserved"
    with pytest.raises(AttemptBudgetError):
        asyncio.run(client.generate(**KWARGS))


def test_cancellation_keeps_request_uncertain():
    def cancel(_):
        raise asyncio.CancelledError()

    budget = MemoryAttemptBudget()
    client = OpenRouterClient(
        api_key="test", attempt_budget=budget, transport=httpx.MockTransport(cancel)
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(client.generate(**KWARGS))
    assert budget.disposition == "uncertain"
    with pytest.raises(AttemptBudgetError):
        asyncio.run(client.generate(**KWARGS))


def test_long_retry_after_does_not_become_immediate_after_restart():
    response = rejection(429)
    response.headers["Retry-After"] = "90"
    budget = MemoryAttemptBudget()
    client = OpenRouterClient(
        api_key="test",
        attempt_budget=budget,
        transport=httpx.MockTransport(lambda _: response),
    )
    with pytest.raises(OpenRouterError):
        asyncio.run(client.generate(**KWARGS))
    assert budget.disposition == "deferred_rejection"
    with pytest.raises(AttemptBudgetError):
        asyncio.run(client.generate(**KWARGS))


def test_admission_bridge_lost_ack_is_not_retried_or_logged(monkeypatch, caplog):
    calls = []

    def lost(*args, **kwargs):
        calls.append((args, kwargs))
        raise subprocess.TimeoutExpired(
            "private-command-marker", 60, output="private-output-marker"
        )

    monkeypatch.setattr(subprocess, "run", lost)
    monkeypatch.setenv("OPENROUTER_API_KEY", "private-key-marker")
    budget = AdmissionAttemptBudget(
        key="run:7", run_id="7", revision="a" * 40, run_attempt="1"
    )
    with pytest.raises(AttemptBudgetError) as error:
        asyncio.run(budget.reserve("b" * 64, 3))
    assert len(calls) == 1 and "OPENROUTER_API_KEY" not in calls[0][1]["env"]
    assert "private-" not in str(error.value) + caplog.text


def request_state(state="response_received"):
    return {
        "state": state,
        "attempts": 1,
        "limit": 3,
        "request_sha256": "b" * 64,
        "http_status": 200,
        "provider_code": None,
        "usage": None,
    }


@pytest.mark.parametrize(
    "stage,code,action",
    [
        ("finding_evidence", "affected_version_not_grounded", "repair_required"),
        ("version_references", "invalid_version_reference", "repair_required"),
        ("report_content", "missing_section", "repair_required"),
        ("analysis", "model_auth_rejected", "repair_required"),
        ("analysis", "model_output_limit_exceeded", "repair_required"),
        ("analysis", "input_budget_exceeded", "repair_required"),
        ("site_publication", "publication_failed", "recover_publication"),
        ("private-stage-marker", "private-code-marker", "reconcile"),
    ],
)
def test_failure_receipt_retains_only_fixed_reason_and_advisory_action(
    tmp_path, stage, code, action
):
    state = {
        "status": "failed",
        "failure": {
            "stage": stage,
            "codes": [code],
            "field": "private-field-marker",
            "message": "private-answer-marker",
            "traceback": "private-secret-marker",
        },
        "analysis_results": {
            "request_metadata": request_state(),
            "exploitation_report": "private-answer-marker",
        },
    }
    path = tmp_path / "receipt.json"
    write_receipt(path, make_receipt(state, environ={}))
    value = read_receipt(path)
    assert value["retry"]["action"] == action
    assert value["request"]["usage"] is None and value["report_generated"] is False
    assert "private-" not in path.read_text()
    assert path.stat().st_mode & 0o777 == 0o600


def test_crash_retains_initial_receipt_and_reserved_snapshot(tmp_path):
    path = tmp_path / "receipt.json"
    write_receipt(path, make_receipt(None, started=True, environ={}))
    record_request(path, request_state("reserved"))
    assert read_receipt(path)["retry"]["action"] == "reconcile"
    finish_receipt(path, None)
    value = read_receipt(path)
    assert value["status"] == "uncertain" and value["request"]["attempts"] == 1
    assert value["retry"]["action"] == "reconcile"


@pytest.mark.parametrize(
    "mutation", ["extra", "bool", "nan", "contradiction", "dynamic_code"]
)
def test_receipt_export_refuses_forged_or_invalid_metadata(mutation):
    receipt = make_receipt({"status": "failed"}, request=request_state(), environ={})
    if mutation == "extra":
        receipt["answer"] = "private-answer-marker"
    elif mutation == "bool":
        receipt["schema_version"] = True
    elif mutation == "nan":
        receipt["request"]["usage"] = {"cost": float("nan")}
    elif mutation == "contradiction":
        receipt["retry"]["action"] = "retry_after"
    else:
        receipt["diagnostic"]["codes"] = ["private-code-marker"]
    with pytest.raises((FailureReceiptError, ValueError)):
        validate_receipt(receipt)


@pytest.mark.parametrize("kind", ["symlink", "large", "permissions"])
def test_read_receipt_refuses_unsafe_files(tmp_path, kind):
    path = tmp_path / "receipt.json"
    write_receipt(path, make_receipt(None, environ={}))
    if kind == "large":
        path.write_bytes(b"x" * 8193)
    elif kind == "permissions":
        path.chmod(0o644)
    else:
        target = tmp_path / "target"
        path.rename(target)
        path.symlink_to(target)
    with pytest.raises(FailureReceiptError):
        read_receipt(path)


def test_workflow_uses_same_admission_and_separate_seven_day_artifact():
    workflow = Path(".github/workflows/generate-report.yml").read_text()
    assert "SENTRYINSIGHT_ATTEMPT_STORE: admission" in workflow
    assert (
        "SENTRYINSIGHT_ADMISSION_KEY: ${{ steps.admission.outputs.admission_key }}"
        in workflow
    )
    assert "scripts/export_failure_receipt.py" in workflow
    artifact = workflow.split(
        "- name: Retain bounded generation diagnostics for seven days", 1
    )[1].split("- name:", 1)[0]
    assert "retention-days: 7" in artifact
    assert "          path: ${{ runner.temp }}/failure-diagnostics\n" in artifact
    assert "path: |" not in artifact
    assert "if-no-files-found: error" in artifact
    exporter = workflow.split(
        "- name: Export bounded failure or completion metadata", 1
    )[1].split("- name:", 1)[0]
    assert '--output "$RUNNER_TEMP/failure-diagnostics/outcome.json"' in exporter
    assert '--triage-output "$RUNNER_TEMP/failure-diagnostics/triage.json"' in exporter
    assert "steps.failure-receipt.outcome == 'success'" in artifact
    assert "retention-days: 90" in workflow
    assert "readmit" not in artifact


@pytest.mark.parametrize("explicit", [None, "b" * 40, "", "bad"])
def test_receipt_uses_explicit_checkout_identity_without_changing_its_schema(explicit):
    env = {"GITHUB_SHA": "a" * 40}
    if explicit is not None:
        env["SENTRYINSIGHT_SOURCE_REVISION"] = explicit
    receipt = make_receipt(None, started=True, environ=env)
    expected = (
        "a" * 40 if explicit is None else explicit if len(explicit) == 40 else None
    )
    assert receipt["source_revision"] == expected
    assert validate_receipt(receipt) == receipt


def test_real_validation_failure_reaches_durable_receipt_and_preserves_last_good(
    tmp_path,
):
    from scripts.export_failure_receipt import main as export
    from src.core.source_review import prepare_source_review, digest, PLAN_KEY
    from test_generation_verification import articles
    from test_reviewed_report import prepared_result
    from test_workflow_guards import import_workflow_with_stubs
    from unittest.mock import patch

    inputs = articles()
    plan = prepare_source_review(inputs)
    result = prepared_result(inputs)
    result["exploitation_report"] = result["exploitation_report"].replace(
        "Not stated in supplied sources.", "Gateway before 99.0"
    )
    result["request_metadata"] = request_state()
    last_good = tmp_path / "index.md"
    last_good.write_text("last-good marker")
    state = {
        "status": "analyzed",
        "analysis_results": result,
        "filtered_articles": inputs,
        PLAN_KEY: plan.packet,
        "articles_fingerprint": digest(
            {"generation_schema": 5, "plan_id": plan.packet["plan_id"]}
        ),
        "config": {"output_path": str(last_good)},
    }
    rejected = asyncio.run(import_workflow_with_stubs().generate_report(state))
    assert rejected["status"] == "failed"
    path = tmp_path / "receipt.json"
    write_receipt(path, make_receipt(rejected, environ={}))
    value = read_receipt(path)
    assert value["diagnostic"]["stage"] == "version_references"
    assert value["diagnostic"]["codes"] == ["invalid_version_reference"]
    assert value["retry"]["action"] == "repair_required"
    assert last_good.read_text() == "last-good marker"
    assert "Gateway before" not in path.read_text()
    output = tmp_path / "export" / "outcome.json"
    with patch("sys.argv", ["export", "--source", str(path), "--output", str(output)]):
        assert export() == 0
    assert read_receipt(output) == value


@pytest.mark.parametrize("failure", [400, 402, 404, 413, 422, "wrong_model"])
def test_actual_permanent_provider_failure_advises_repair(failure):
    from src.core.analysis_errors import classify_analysis_error

    if failure == "wrong_model":
        payload = success().json()
        payload["model"] = "other/model"
        response = httpx.Response(200, json=payload)
    else:
        response = rejection(failure)
    calls = []

    def handler(request):
        calls.append(request)
        return response

    client = OpenRouterClient(api_key="test", transport=httpx.MockTransport(handler))
    with pytest.raises(OpenRouterError) as caught:
        asyncio.run(client.generate(**KWARGS))
    error_class, _ = classify_analysis_error(caught.value)
    state = {
        "status": "failed",
        "failure": {"stage": "analysis", "codes": ["analysis_failed", error_class]},
        "analysis_results": {"request_metadata": client.last_request},
    }
    receipt = make_receipt(state, environ={})
    assert receipt["request"]["state"] == "permanent_rejection"
    assert receipt["retry"]["action"] == "repair_required"
    if failure == "wrong_model":
        assert "model_identity_mismatch" in receipt["diagnostic"]["codes"]
    assert len(calls) == 1


def failed_request_receipt(monkeypatch, *responses, model=MODEL, **options):
    """The receipt of a run whose sends got these responses; the last repeats."""
    from src.core.analysis_errors import classify_analysis_error

    remaining = list(responses)

    async def no_wait(_seconds):
        pass

    def handler(request):
        response = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    client = OpenRouterClient(
        api_key="test", transport=httpx.MockTransport(handler), **options
    )
    with pytest.raises(OpenRouterError) as caught:
        asyncio.run(client.generate(**{**KWARGS, "model": model}))
    assert len(remaining) == 1, "not every response was used"
    error_class, _ = classify_analysis_error(caught.value)
    state = {
        "status": "failed",
        "failure": {"stage": "analysis", "codes": ["analysis_failed", error_class]},
        "analysis_results": {"request_metadata": client.last_request},
        "repair_attempts": [
            {"attempt": 1, "kind": "original", "outcome": "rejected"},
        ],
    }
    return make_receipt(state, environ={})


@pytest.mark.parametrize(
    "responses",
    [
        *([rejection(code)] for code in (400, 401, 402, 403, 404, 413, 422, 429, 503)),
        [
            httpx.Response(
                429, headers={"Retry-After": "3600"}, json=rejection(429).json()
            )
        ],
        [httpx.ConnectError("never connected")],
        [httpx.ConnectTimeout("never connected")],
        [httpx.ConnectError("never connected"), rejection(429), rejection(404)],
    ],
)
def test_a_refused_report_request_settles_the_run(monkeypatch, responses):
    receipt = failed_request_receipt(monkeypatch, *responses)
    assert receipt["request"]["attempts"] >= 1
    assert is_conclusive_failure(receipt)


def test_a_send_with_no_time_left_to_repeat_settles_the_run(monkeypatch):
    receipt = failed_request_receipt(
        monkeypatch, httpx.ConnectError("never connected"), total_timeout=20
    )
    assert receipt["request"]["state"] == "deferred_rejection"
    assert receipt["request"]["attempts"] == 1
    assert is_conclusive_failure(receipt)


def answered(**changes):
    return httpx.Response(200, json={**success().json(), **changes})


CUT_OFF = answered(
    choices=[{"finish_reason": "length", "message": {"content": "partial"}}]
)
MAY_HAVE_RUN = [
    httpx.ReadTimeout("sent"),
    httpx.WriteTimeout("sent"),
    httpx.RemoteProtocolError("sent"),
    httpx.Response(503),
    httpx.Response(200, json={}),
    httpx.Response(404, text="not json"),
    rejection(404, usage={"total_tokens": 5}),
    rejection(404, choices=[]),
    rejection(429, usage={"total_tokens": 5}),
    # The provider may fail after the model started.
    *(rejection(code) for code in (408, 500, 502, 504)),
    *(
        httpx.Response(200, json=rejection(code).json())
        for code in (404, 408, 429, 500, 502, 503, 504)
    ),
    # The status and the provider's own code disagree.
    httpx.Response(502, json=rejection(400).json()),
    httpx.Response(400, json=rejection(502).json()),
    answered(model="other/model"),
    CUT_OFF,
]


@pytest.mark.parametrize("response", MAY_HAVE_RUN)
def test_a_report_request_that_may_have_run_stays_unresolved(monkeypatch, response):
    receipt = failed_request_receipt(monkeypatch, response)
    assert receipt["request"]["attempts"] >= 1
    assert not is_conclusive_failure(receipt)


@pytest.mark.parametrize("last", [rejection(404), httpx.ConnectError("never sent")])
@pytest.mark.parametrize(
    "first", [CUT_OFF, httpx.Response(200, json=rejection(502).json())]
)
def test_a_later_refusal_does_not_settle_an_earlier_send(monkeypatch, first, last):
    receipt = failed_request_receipt(
        monkeypatch, first, last, output_limit_recovery=True
    )
    assert receipt["request"]["attempts"] >= 2
    assert not is_conclusive_failure(receipt)


@pytest.mark.parametrize(
    "backup,settles",
    [
        (rejection(404), True),
        (rejection(429), True),
        (rejection(502), False),
        (httpx.Response(200, json=rejection(502).json()), False),
        (httpx.ReadTimeout("sent"), False),
    ],
)
def test_the_paid_backup_settles_only_when_it_was_refused(monkeypatch, backup, settles):
    receipt = failed_request_receipt(
        monkeypatch,
        rejection(429),
        backup,
        model=parse_model_selection(DEFAULT_MODEL),
        fallback_model="",
    )
    assert receipt["request"]["attempts"] == 2
    assert is_conclusive_failure(receipt) is settles


def test_a_lost_attempt_record_stays_unresolved(monkeypatch):
    class Lost(MemoryAttemptBudget):
        async def finish(self, *_args, **_kwargs):
            raise AttemptBudgetError()

    seen = []
    client = OpenRouterClient(
        api_key="test",
        transport=httpx.MockTransport(lambda _request: rejection(404)),
        attempt_budget=Lost(),
        on_request=lambda value: seen.append(dict(value)),
    )
    with pytest.raises(AttemptBudgetError):
        asyncio.run(client.generate(**KWARGS))
    assert (seen[-1]["state"], seen[-1]["unprocessed"]) == ("uncertain", False)


@pytest.mark.parametrize(
    "fault,code,stage",
    [
        ("fingerprint", "source_review_fingerprint_mismatch", "source_review"),
        ("write_packet", "review_packet_write_failed", "source_review"),
        ("preflight_recovery", "publication_recovery_required", "site_publication"),
        (
            "publication_recovery_required",
            "publication_recovery_required",
            "site_publication",
        ),
        ("publication_rolled_back", "publication_rolled_back", "site_publication"),
        ("invalid_publication_stage", "invalid_publication_stage", "site_publication"),
        ("filesystem_error", "filesystem_error", "site_publication"),
    ],
)
def test_actual_workflow_failures_keep_fixed_reasons(
    tmp_path, monkeypatch, fault, code, stage
):
    from src.core.publication_transaction import PublicationError
    from test_review_pipeline import load_modules, state_for
    from test_reviewed_report import prepared_result
    from test_version_references import source

    _, workflow = load_modules()
    inputs = [source("A campaign advisory.", "good")]
    state = asyncio.run(workflow.filter_articles(state_for(tmp_path, inputs)))
    state["analysis_results"] = {
        **prepared_result(inputs),
        "request_metadata": request_state(),
    }
    last_good = tmp_path / "index.md"
    from src.core.reviewed_report import resolve_reviewed_analysis

    original = resolve_reviewed_analysis(prepared_result(inputs)).source
    last_good.write_text(original)

    def fail(*_):
        if fault in {"write_packet", "filesystem_error"}:
            raise OSError("private-filesystem-marker")
        raise PublicationError(code)

    if fault == "fingerprint":
        state["articles_fingerprint"] = "c" * 64
    elif fault == "write_packet":
        monkeypatch.setattr(workflow, "write_review_packet", fail)
    elif fault == "preflight_recovery":
        monkeypatch.setattr(workflow, "ensure_no_pending_publication", fail)
    else:
        monkeypatch.setattr(workflow, "promote_artifacts", fail)
    rejected = asyncio.run(workflow.generate_report(state))
    assert rejected["status"] == "failed"
    receipt = make_receipt(rejected, environ={})
    assert receipt["diagnostic"]["codes"] == [code]
    assert receipt["diagnostic"]["stage"] == stage
    if stage == "site_publication":
        assert receipt["retry"]["action"] == "recover_publication"
    assert last_good.read_text() == original
    assert "private-filesystem-marker" not in str(receipt)


def test_receipt_keeps_bounded_token_breakdown_and_latency():
    from src.core.failure_receipt import sanitize_request

    request = {
        **request_state(),
        "usage": {
            "prompt_tokens": 62963,
            "cached_tokens": 0,
            "completion_tokens": 30000,
            "reasoning_tokens": 4000,
            "cost": 0,
            "content": "private text",
        },
        "elapsed_seconds": 161.7,
    }
    sanitized = sanitize_request(request)
    assert sanitized["usage"] == {
        "prompt_tokens": 62963,
        "cached_tokens": 0,
        "completion_tokens": 30000,
        "reasoning_tokens": 4000,
        "cost": 0,
    }
    assert sanitized["elapsed_seconds"] == 161.7
    for bad in (float("nan"), -1, 10**6, "161.7", True):
        assert (
            sanitize_request({**request, "elapsed_seconds": bad})["elapsed_seconds"]
            is None
        )


def test_malformed_markdown_failure_receipt_retains_line_and_excerpt(tmp_path):
    from src.core.source_review import prepare_source_review, digest, PLAN_KEY
    from test_generation_verification import articles
    from test_reviewed_report import prepared_result
    from test_workflow_guards import import_workflow_with_stubs

    inputs = articles()
    plan = prepare_source_review(inputs)
    result = prepared_result(inputs)
    result["exploitation_report"] += "\n- **Mitigation:**\n"
    result["request_metadata"] = request_state()
    last_good = tmp_path / "index.md"
    last_good.write_text("last-good marker")
    state = {
        "status": "analyzed",
        "analysis_results": result,
        "filtered_articles": inputs,
        PLAN_KEY: plan.packet,
        "articles_fingerprint": digest(
            {"generation_schema": 5, "plan_id": plan.packet["plan_id"]}
        ),
        "config": {"output_path": str(last_good)},
    }
    rejected = asyncio.run(import_workflow_with_stubs().generate_report(state))
    assert rejected["status"] == "failed"
    path = tmp_path / "receipt.json"
    write_receipt(path, make_receipt(rejected, environ={}))
    value = read_receipt(path)
    diag = value["diagnostic"]
    assert diag["stage"] == "report_content"
    assert diag["codes"] == ["malformed_markdown"]
    assert diag["markdown_reason"] == "missing_bold_label_description"
    assert isinstance(diag["markdown_line"], int) and diag["markdown_line"] >= 1
    assert diag["markdown_excerpt"] == "- **Mitigation:**"
    assert value["retry"]["action"] == "repair_required"
    assert last_good.read_text() == "last-good marker"


def test_artifact_rejection_receipt_and_log_keep_fixed_reason_without_text(
    tmp_path, caplog
):
    from src.core.source_review import prepare_source_review, digest, PLAN_KEY
    from test_generation_verification import articles
    from test_reviewed_report import prepared_result
    from test_workflow_guards import import_workflow_with_stubs

    inputs = articles()
    plan = prepare_source_review(inputs)
    result = prepared_result(inputs)
    result["exploitation_report"] = result["exploitation_report"].replace(
        "**Severity**: unknown", "**Severity**: urgent-private-marker"
    )
    result["request_metadata"] = request_state()
    last_good = tmp_path / "index.md"
    last_good.write_text("last-good marker")
    state = {
        "status": "analyzed",
        "analysis_results": result,
        "filtered_articles": inputs,
        PLAN_KEY: plan.packet,
        "articles_fingerprint": digest(
            {"generation_schema": 5, "plan_id": plan.packet["plan_id"]}
        ),
        "config": {"output_path": str(last_good)},
    }
    rejected = asyncio.run(import_workflow_with_stubs().generate_report(state))
    assert rejected["status"] == "failed"
    path = tmp_path / "receipt.json"
    write_receipt(path, make_receipt(rejected, environ={}))
    value = read_receipt(path)
    diag = value["diagnostic"]
    assert diag["stage"] == "report_artifact"
    assert diag["codes"] == ["artifact_rejected"]
    assert diag["artifact_reason"] == "invalid_triage_value"
    assert diag["field"] == "Severity"
    assert diag["finding_index"] == 1
    assert value["retry"]["action"] == "repair_required"
    assert "urgent-private-marker" not in path.read_text()
    assert "urgent-private-marker" not in caplog.text
    assert "invalid_triage_value" in caplog.text
    assert last_good.read_text() == "last-good marker"
