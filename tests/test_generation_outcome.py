"""Regression tests for conclusive validation outcomes and admission safety."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

from scripts.export_failure_receipt import main as export_failure_receipt_main
from src.core.failure_receipt import (
    MAX_ATTEMPT_LINES,
    is_conclusive_failure,
    make_receipt,
    resolve_generation_outcome,
    write_receipt,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "generate-report.yml"
_RUNTIME_ENV_KEYS = (
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
    "DYLD_FALLBACK_LIBRARY_PATH",
    "PYTHONHOME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)

_IDENTITY_ENV = {
    "GITHUB_RUN_ID": "51668579810",
    "GITHUB_RUN_ATTEMPT": "1",
    "SENTRYINSIGHT_ADMISSION_KEY": "digest:" + "c" * 40,
    "SENTRYINSIGHT_SOURCE_REVISION": "a" * 40,
}


def _request(
    state: str = "response_received",
    *,
    attempts: int = 1,
    limit: int = 3,
) -> dict:
    return {
        "state": state,
        "attempts": attempts,
        "limit": limit,
        "request_sha256": "b" * 64,
        "http_status": 200 if state == "response_received" else None,
        "provider_code": None,
        "usage": None,
    }


def _attempt(
    attempt: int,
    *,
    kind: str = "original",
    failure_class: str = "fail_fast",
    rule: str = "invalid_reporting_field_count",
    outcome: str = "rejected",
    finding_index: int | None = 14,
    field: str | None = "Reporting",
) -> dict:
    return {
        "attempt": attempt,
        "kind": kind,
        "failure_class": failure_class,
        "rule": rule,
        "finding_index": finding_index,
        "field": field,
        "outcome": outcome,
        "request_sha256": "b" * 64,
    }


def _receipt_for(
    *,
    status: str = "failed",
    stage: str = "reporting_identity",
    codes: list[str] | None = None,
    field: str | None = "Reporting",
    finding_index: int | None = 14,
    request: dict | None = None,
    attempts: list[dict] | None = None,
    issues_truncated: bool = False,
    artifact_reason: str | None = None,
    environ: dict[str, str] | None = None,
) -> dict:
    diagnostic: dict = {
        "stage": stage,
        "codes": codes if codes is not None else ["invalid_reporting_field_count"],
        "field": field,
        "finding_index": finding_index,
        "issues_truncated": issues_truncated,
    }
    if artifact_reason is not None:
        diagnostic["artifact_reason"] = artifact_reason
    state: dict = {
        "status": status,
        "report_generated": False,
        "failure_diagnostic": diagnostic,
        "repair_attempts": attempts if attempts is not None else [_attempt(1)],
    }
    return make_receipt(
        state,
        request=request if request is not None else _request(),
        environ=_IDENTITY_ENV if environ is None else environ,
    )


def _record_outcome_step() -> dict:
    doc = yaml.load(WORKFLOW_PATH.read_text(), Loader=yaml.BaseLoader)
    return next(
        step
        for step in doc["jobs"]["generate-report"]["steps"]
        if step.get("name") == "Record generation outcome"
    )


@pytest.mark.parametrize(
    ("stage", "codes", "field", "artifact_reason", "attempts", "truncated"),
    [
        (
            "reporting_identity",
            ["invalid_reporting_field_count"],
            "Reporting",
            None,
            [_attempt(1)],
            False,
        ),
        (
            "reporting_identity",
            ["unknown_reporting_source"],
            "Reporting",
            None,
            [_attempt(1, rule="unknown_reporting_source")],
            False,
        ),
        (
            "reporting_identity",
            ["quarantined_reporting_source"],
            "Reporting",
            None,
            [_attempt(1, rule="quarantined_reporting_source")],
            False,
        ),
        (
            "reporting_identity",
            ["duplicate_reporting_source"],
            "Reporting",
            None,
            [_attempt(1, rule="duplicate_reporting_source")],
            False,
        ),
        (
            "reporting_identity",
            ["invalid_reporting_source_syntax"],
            "Reporting",
            None,
            [_attempt(1, rule="invalid_reporting_source_syntax")],
            False,
        ),
        (
            "reporting_identity",
            ["reporting_identity_rejected"],
            "Reporting",
            None,
            [_attempt(1, rule="reporting_identity_rejected")],
            False,
        ),
        (
            "candidate_structure",
            ["duplicate_section"],
            None,
            None,
            [_attempt(1, failure_class="repairable", rule="duplicate_section")],
            False,
        ),
        (
            "report_policy",
            ["virtual_event_promotion"],
            None,
            None,
            [_attempt(1, rule="virtual_event_promotion")],
            False,
        ),
        (
            "version_references",
            ["invalid_version_reference"],
            "Affected Versions",
            None,
            [_attempt(1, failure_class="repairable", rule="invalid_version_reference")],
            False,
        ),
        (
            "finding_evidence",
            ["affected_version_not_grounded"],
            "Affected Versions",
            None,
            [
                _attempt(
                    1, failure_class="repairable", rule="affected_version_not_grounded"
                )
            ],
            False,
        ),
        (
            "report_content",
            ["malformed_markdown", "missing_descriptive_finding_title"],
            None,
            None,
            [_attempt(1, failure_class="repairable", rule="malformed_markdown")],
            True,
        ),
        (
            "report_artifact",
            ["artifact_rejected"],
            "Severity",
            "invalid_triage_value",
            [_attempt(1, failure_class="repairable", rule="invalid_triage_value")],
            False,
        ),
        (
            "report_validation",
            ["insufficient_valid_findings"],
            None,
            None,
            [
                _attempt(
                    1,
                    failure_class="repairable",
                    rule="invalid_cve_ids",
                    outcome="rejected",
                ),
                _attempt(
                    2,
                    kind="repair_finding",
                    failure_class="repairable",
                    rule="invalid_cve_ids",
                    outcome="splice_rejected",
                ),
                _attempt(
                    3,
                    kind="drop_finding",
                    failure_class="fail_fast",
                    rule="insufficient_valid_findings",
                    outcome="blocked_min_findings",
                ),
            ],
            False,
        ),
    ],
)
def test_conclusive_post_response_validation_rejections_map_to_not_published(
    tmp_path, stage, codes, field, artifact_reason, attempts, truncated
):
    receipt = _receipt_for(
        stage=stage,
        codes=codes,
        field=field,
        artifact_reason=artifact_reason,
        attempts=attempts,
        issues_truncated=truncated,
    )
    path = tmp_path / "outcome.json"
    write_receipt(path, receipt)
    assert is_conclusive_failure(
        receipt,
        admission_key=_IDENTITY_ENV["SENTRYINSIGHT_ADMISSION_KEY"],
        run_id=_IDENTITY_ENV["GITHUB_RUN_ID"],
        run_attempt=_IDENTITY_ENV["GITHUB_RUN_ATTEMPT"],
        source_revision=_IDENTITY_ENV["SENTRYINSIGHT_SOURCE_REVISION"],
    )
    assert (
        resolve_generation_outcome(
            generate_outcome="failure",
            receipt_path=path,
            receipt_exported="success",
            admission_key=_IDENTITY_ENV["SENTRYINSIGHT_ADMISSION_KEY"],
            run_id=_IDENTITY_ENV["GITHUB_RUN_ID"],
            run_attempt=_IDENTITY_ENV["GITHUB_RUN_ATTEMPT"],
            source_revision=_IDENTITY_ENV["SENTRYINSIGHT_SOURCE_REVISION"],
        )
        == "not-published"
    )


@pytest.mark.parametrize(
    "state",
    [
        "not_sent",
        "reserved",
        "uncertain",
        "retryable_rejection",
        "deferred_rejection",
        "permanent_rejection",
    ],
)
def test_non_received_request_states_stay_unresolved(tmp_path, state):
    receipt = _receipt_for(
        request=_request(state, attempts=0 if state == "not_sent" else 1)
    )
    path = tmp_path / "outcome.json"
    write_receipt(path, receipt)
    assert (
        resolve_generation_outcome(
            generate_outcome="failure",
            receipt_path=path,
            receipt_exported="success",
            admission_key=_IDENTITY_ENV["SENTRYINSIGHT_ADMISSION_KEY"],
            run_id=_IDENTITY_ENV["GITHUB_RUN_ID"],
            run_attempt=_IDENTITY_ENV["GITHUB_RUN_ATTEMPT"],
            source_revision=_IDENTITY_ENV["SENTRYINSIGHT_SOURCE_REVISION"],
        )
        == "failed"
    )


@pytest.mark.parametrize(
    ("label", "kwargs"),
    [
        ("zero_attempts", {"request": _request("response_received", attempts=0)}),
        ("status_uncertain", {"status": "uncertain"}),
        ("status_started", {"status": "started"}),
        (
            "analysis_output_limit",
            {"stage": "analysis", "codes": ["model_output_limit_exceeded"]},
        ),
        (
            "analysis_auth_rejected",
            {"stage": "analysis", "codes": ["model_auth_rejected"]},
        ),
        (
            "analysis_budget_unresolved",
            {"stage": "analysis", "codes": ["request_budget_unresolved"]},
        ),
        ("fetch_failure", {"stage": "fetch", "codes": ["feed_fetch_failed"]}),
        (
            "site_publication_failure",
            {"stage": "site_publication", "codes": ["publication_failed"]},
        ),
        (
            "report_output_config_failure",
            {"stage": "report_output", "codes": ["report_output_name_invalid"]},
        ),
        (
            "unknown_validation_stage",
            {"stage": "unknown_validation_stage", "codes": ["malformed_markdown"]},
        ),
        (
            "unclassified_code",
            {
                "stage": "reporting_identity",
                "codes": ["unclassified_validation_failure"],
            },
        ),
        (
            "review_packet_write_failed",
            {"stage": "source_review", "codes": ["review_packet_write_failed"]},
        ),
        (
            "source_review_plan_mismatch",
            {"stage": "source_review", "codes": ["source_review_plan_mismatch"]},
        ),
        (
            "repair_request_failed",
            {
                "stage": "report_artifact",
                "codes": ["artifact_rejected"],
                "artifact_reason": "invalid_cve_ids",
                "attempts": [
                    _attempt(
                        1,
                        failure_class="repairable",
                        rule="invalid_cve_ids",
                        outcome="rejected",
                    ),
                    _attempt(
                        2,
                        kind="repair_finding",
                        failure_class="transient",
                        rule="model_provider_unavailable",
                        outcome="repair_request_failed",
                    ),
                ],
            },
        ),
        (
            "repair_budget_refused",
            {
                "stage": "report_artifact",
                "codes": ["artifact_rejected"],
                "artifact_reason": "invalid_cve_ids",
                "attempts": [
                    _attempt(
                        1,
                        failure_class="repairable",
                        rule="invalid_cve_ids",
                        outcome="rejected",
                    ),
                    _attempt(
                        2,
                        kind="repair_finding",
                        failure_class="repairable",
                        rule="invalid_cve_ids",
                        outcome="budget_refused",
                    ),
                ],
            },
        ),
        (
            "truncated_attempt_history",
            {
                "attempts": [
                    _attempt(index, outcome="rejected")
                    for index in range(1, MAX_ATTEMPT_LINES + 1)
                ]
            },
        ),
    ],
)
def test_uncertain_infrastructure_and_repair_failures_stay_unresolved(
    tmp_path, label, kwargs
):
    receipt = _receipt_for(**kwargs)
    path = tmp_path / f"{label}.json"
    write_receipt(path, receipt)
    assert (
        resolve_generation_outcome(
            generate_outcome="failure",
            receipt_path=path,
            receipt_exported="success",
            admission_key=_IDENTITY_ENV["SENTRYINSIGHT_ADMISSION_KEY"],
            run_id=_IDENTITY_ENV["GITHUB_RUN_ID"],
            run_attempt=_IDENTITY_ENV["GITHUB_RUN_ATTEMPT"],
            source_revision=_IDENTITY_ENV["SENTRYINSIGHT_SOURCE_REVISION"],
        )
        == "failed"
    ), label


def _before_any_request(stage: str, codes: list[str], **changes) -> dict:
    kwargs = {
        "request": {**_request("not_sent", attempts=0), "request_sha256": None},
        "attempts": [],
        "field": None,
        "finding_index": None,
        **changes,
    }
    return _receipt_for(stage=stage, codes=codes, **kwargs)


@pytest.mark.parametrize(
    ("stage", "codes"),
    [
        ("fetch", ["feed_fetch_failed"]),
        ("fetch", ["feed_url_missing"]),
        ("source_review", ["conflicting_source_metadata"]),
        ("source_review", ["review_packet_write_failed"]),
        ("analysis", ["analysis_failed", "input_budget_exceeded"]),
    ],
)
def test_failures_before_any_report_request_are_conclusive(stage, codes):
    assert is_conclusive_failure(_before_any_request(stage, codes))
    # The same failure says nothing about a request that was made.
    for state in ("reserved", "uncertain", "response_received"):
        for attempts in (0, 1):
            request = _request(state, attempts=attempts)
            made = _before_any_request(stage, codes, request=request)
            assert not is_conclusive_failure(made)


@pytest.mark.parametrize(
    ("stage", "codes"),
    [
        ("analysis", ["analysis_failed", "request_budget_unresolved"]),
        ("analysis", ["analysis_failed", "analysis_exception"]),
        ("site_publication", ["publication_recovery_required"]),
        ("source_review", ["not_a_known_code"]),
    ],
)
def test_other_failures_without_a_recorded_request_stay_unresolved(stage, codes):
    assert not is_conclusive_failure(_before_any_request(stage, codes))


@pytest.mark.parametrize(
    "codes",
    [
        ["analysis_failed", "request_budget_unresolved"],
        ["analysis_failed", "analysis_exception"],
        ["analysis_failed", "model_identity_mismatch"],
    ],
)
def test_a_refusal_with_another_failure_stays_unresolved(codes):
    refused = {**_request("permanent_rejection"), "unprocessed": True}
    attempts = [_attempt(1)]
    kwargs = {"stage": "analysis", "request": refused, "attempts": attempts}
    assert is_conclusive_failure(
        _receipt_for(codes=["analysis_failed", "model_request_failed"], **kwargs)
    )
    assert not is_conclusive_failure(_receipt_for(codes=codes, **kwargs))


def test_a_refusal_not_marked_unprocessed_stays_unresolved():
    refused = {**_request("permanent_rejection"), "http_status": 404}
    codes = ["analysis_failed", "model_request_failed"]
    for request, conclusive in (
        ({**refused, "unprocessed": True}, True),
        ({**refused, "unprocessed": False}, False),
        (refused, False),
    ):
        receipt = _receipt_for(stage="analysis", codes=codes, request=request)
        assert is_conclusive_failure(receipt) is conclusive


def test_missing_unexported_invalid_or_mismatched_receipt_stays_unresolved(tmp_path):
    receipt = _receipt_for()
    path = tmp_path / "outcome.json"
    write_receipt(path, receipt)
    base = {
        "generate_outcome": "failure",
        "receipt_path": path,
        "receipt_exported": "success",
        "admission_key": _IDENTITY_ENV["SENTRYINSIGHT_ADMISSION_KEY"],
        "run_id": _IDENTITY_ENV["GITHUB_RUN_ID"],
        "run_attempt": _IDENTITY_ENV["GITHUB_RUN_ATTEMPT"],
        "source_revision": _IDENTITY_ENV["SENTRYINSIGHT_SOURCE_REVISION"],
    }
    assert resolve_generation_outcome(**base) == "not-published"
    assert resolve_generation_outcome(**{**base, "receipt_exported": "failure"}) == (
        "failed"
    )
    assert resolve_generation_outcome(
        **{**base, "receipt_path": tmp_path / "none"}
    ) == ("failed")
    assert resolve_generation_outcome(**{**base, "admission_key": "run:999"}) == (
        "failed"
    )
    assert resolve_generation_outcome(**{**base, "admission_key": ""}) == "failed"
    assert resolve_generation_outcome(**{**base, "run_id": "999"}) == "failed"
    assert resolve_generation_outcome(**{**base, "run_attempt": "2"}) == "failed"
    assert resolve_generation_outcome(**{**base, "source_revision": "d" * 40}) == (
        "failed"
    )

    # Unsafe permissions or symlink must fail closed.
    path.chmod(0o644)
    assert resolve_generation_outcome(**base) == "failed"
    path.chmod(0o600)
    link = tmp_path / "link.json"
    link.symlink_to(path)
    assert resolve_generation_outcome(**{**base, "receipt_path": link}) == "failed"

    # Tampered receipt fails canonical validation.
    tampered = dict(receipt)
    tampered["extra"] = "forged"
    assert not is_conclusive_failure(tampered)


def test_standard_workflow_outcome_branches_are_preserved():
    assert resolve_generation_outcome(generate_outcome="cancelled") == "cancelled"
    assert (
        resolve_generation_outcome(generate_outcome="success", published="true")
        == "published"
    )
    assert (
        resolve_generation_outcome(generate_outcome="success", published="false")
        == "unchanged"
    )
    assert (
        resolve_generation_outcome(
            generate_outcome="success",
            report_generated="false",
            review_delivered="success",
        )
        == "unchanged"
    )
    assert (
        resolve_generation_outcome(
            generate_outcome="success",
            report_generated="true",
            review_delivered="failure",
        )
        == "not-published"
    )
    assert resolve_generation_outcome(generate_outcome="skipped") == "failed"


def _init_admission_workspace(tmp_path: Path) -> tuple[Path, Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    remote = tmp_path / "remote.git"

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args],
            cwd=repo,
            env={
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_AUTHOR_NAME": "Fixture",
                "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                "GIT_COMMITTER_NAME": "Fixture",
                "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            },
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()

    subprocess.run(
        ["git", "init", "--bare", str(remote)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    git("init", "--initial-branch=main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")
    git("remote", "add", "origin", str(remote))

    shutil.copytree(
        REPO_ROOT / "publication",
        repo / "publication",
        ignore=shutil.ignore_patterns("test"),
    )
    shutil.copytree(REPO_ROOT / "src", repo / "src")
    (repo / "scripts").mkdir()
    shutil.copy2(
        REPO_ROOT / "scripts" / "resolve_generation_outcome.py",
        repo / "scripts" / "resolve_generation_outcome.py",
    )
    (repo / ".venv").symlink_to(REPO_ROOT / ".venv")

    git("add", "publication", "src", "scripts")
    git("commit", "-m", "Offline admission fixture")
    revision = git("rev-parse", "HEAD")
    git("push", "origin", "HEAD:main")
    return repo, remote, revision


def _read_admission_records(remote: Path) -> list[dict]:
    return json.loads(
        subprocess.check_output(
            [
                "git",
                "--git-dir",
                str(remote),
                "show",
                "publication-admission:state.json",
            ],
            text=True,
        )
    )["records"]


def _run_record_outcome_step(
    *,
    repo: Path,
    runner_temp: Path,
    github_output: Path,
    admission_key: str,
    run_id: str,
    source_revision: str,
    generate_outcome: str,
    receipt_exported: str = "success",
    binding: str = "none",
) -> subprocess.CompletedProcess[str]:
    step = _record_outcome_step()
    script = step["run"]
    env = {key: value for key in _RUNTIME_ENV_KEYS if (value := os.environ.get(key))}
    env.update(
        {
            "PATH": os.environ["PATH"],
            "HOME": str(runner_temp),
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_REPOSITORY": "fixture/report",
            "GITHUB_OUTPUT": str(github_output),
            "GITHUB_RUN_ID": run_id,
            "GITHUB_RUN_ATTEMPT": "1",
            "SENTRYINSIGHT_ADMISSION_GITHUB_TOKEN": "fixture-token",
            "ADMISSION_KEY": admission_key,
            "BINDING": binding,
            "GENERATE": generate_outcome,
            "PUBLISHED": "",
            "REPORT_GENERATED": "false",
            "REVIEW_DELIVERED": "success",
            "FAILURE_RECEIPT_OUTCOME": receipt_exported,
            "SOURCE_REVISION": source_revision,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": str(repo),
        }
    )
    bash_path = shutil.which("bash") or "/bin/bash"
    return subprocess.run(
        [bash_path, "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "failure",
    [
        {
            "stage": "reporting_identity",
            "codes": ["invalid_reporting_field_count"],
            "field": "Reporting",
            "finding_index": 14,
        },
        {
            "stage": "analysis",
            "codes": ["analysis_failed", "model_request_failed"],
            "field": None,
            "finding_index": None,
            "request": {
                **_request("permanent_rejection"),
                "http_status": 404,
                "provider_code": 404,
                "unprocessed": True,
            },
        },
    ],
    ids=["answer_rejected", "request_refused"],
)
def test_workflow_record_outcome_step_settles_conclusive_failure(
    tmp_path, monkeypatch, failure
):
    repo, remote, revision = _init_admission_workspace(tmp_path)
    event_path = tmp_path / "event.json"
    event_path.write_text("{}")

    admit_first = json.loads(
        subprocess.check_output(
            [
                "node",
                "publication/cli.js",
                "admit",
                "--event-name",
                "schedule",
                "--event-path",
                str(event_path),
                "--run-id",
                "101",
                "--run-attempt",
                "1",
            ],
            cwd=repo,
            text=True,
        )
    )
    assert admit_first["decision"] == "admitted"
    key = admit_first["admission_key"]
    subprocess.run(
        [
            "node",
            "publication/cli.js",
            "invoked",
            "--key",
            key,
            "--run-id",
            "101",
        ],
        cwd=repo,
        check=True,
        stdout=subprocess.DEVNULL,
    )

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    raw_receipt = runner_temp / "sentryinsight-failure.json"
    exported_receipt = runner_temp / "failure-diagnostics" / "outcome.json"
    receipt = _receipt_for(
        **failure,
        environ={
            "GITHUB_RUN_ID": "101",
            "GITHUB_RUN_ATTEMPT": "1",
            "SENTRYINSIGHT_ADMISSION_KEY": key,
            "SENTRYINSIGHT_SOURCE_REVISION": revision,
        },
    )
    write_receipt(raw_receipt, receipt)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "export_failure_receipt.py",
            "--source",
            str(raw_receipt),
            "--output",
            str(exported_receipt),
        ],
    )
    assert export_failure_receipt_main() == 0

    github_output = tmp_path / "github-output"
    completed = _run_record_outcome_step(
        repo=repo,
        runner_temp=runner_temp,
        github_output=github_output,
        admission_key=key,
        run_id="101",
        source_revision=revision,
        generate_outcome="failure",
    )
    assert completed.returncode == 0 and completed.stderr == "", completed.stderr
    assert "outcome=not-published" in github_output.read_text().splitlines()

    records = _read_admission_records(remote)
    assert any(
        record.get("admission_key") == key
        and record.get("stage") == "completed"
        and record.get("outcome") == "not-published"
        for record in records
    )

    # Next scheduled run proceeds without requiring manual readmission.
    admit_next = json.loads(
        subprocess.check_output(
            [
                "node",
                "publication/cli.js",
                "admit",
                "--event-name",
                "schedule",
                "--event-path",
                str(event_path),
                "--run-id",
                "102",
                "--run-attempt",
                "1",
            ],
            cwd=repo,
            text=True,
        )
    )
    assert admit_next["decision"] == "admitted"
    assert admit_next["admission_key"] == "run:102"


def test_workflow_record_outcome_step_keeps_uncertain_failure_unresolved_until_readmit(
    tmp_path,
):
    repo, remote, revision = _init_admission_workspace(tmp_path)
    event_path = tmp_path / "event.json"
    event_path.write_text("{}")

    admit_first = json.loads(
        subprocess.check_output(
            [
                "node",
                "publication/cli.js",
                "admit",
                "--event-name",
                "schedule",
                "--event-path",
                str(event_path),
                "--run-id",
                "201",
                "--run-attempt",
                "1",
            ],
            cwd=repo,
            text=True,
        )
    )
    key = admit_first["admission_key"]
    subprocess.run(
        [
            "node",
            "publication/cli.js",
            "invoked",
            "--key",
            key,
            "--run-id",
            "201",
        ],
        cwd=repo,
        check=True,
        stdout=subprocess.DEVNULL,
    )

    runner_temp = tmp_path / "runner-temp"
    exported_receipt = runner_temp / "failure-diagnostics" / "outcome.json"
    receipt = _receipt_for(
        stage="analysis",
        codes=["analysis_failed", "model_request_failed"],
        field=None,
        finding_index=None,
        request=_request("uncertain", attempts=1),
        environ={
            "GITHUB_RUN_ID": "201",
            "GITHUB_RUN_ATTEMPT": "1",
            "SENTRYINSIGHT_ADMISSION_KEY": key,
            "SENTRYINSIGHT_SOURCE_REVISION": revision,
        },
    )
    write_receipt(exported_receipt, receipt)

    github_output = tmp_path / "github-output"
    completed = _run_record_outcome_step(
        repo=repo,
        runner_temp=runner_temp,
        github_output=github_output,
        admission_key=key,
        run_id="201",
        source_revision=revision,
        generate_outcome="failure",
    )
    assert completed.returncode == 0 and completed.stderr == "", completed.stderr
    assert "outcome=failed" in github_output.read_text().splitlines()

    records = _read_admission_records(remote)
    assert any(
        record.get("admission_key") == key
        and record.get("stage") == "unresolved"
        and record.get("outcome") == "failed"
        for record in records
    )

    # An existing unresolved record blocks subsequent runs until explicit readmit.
    blocked = json.loads(
        subprocess.check_output(
            [
                "node",
                "publication/cli.js",
                "admit",
                "--event-name",
                "schedule",
                "--event-path",
                str(event_path),
                "--run-id",
                "202",
                "--run-attempt",
                "1",
            ],
            cwd=repo,
            text=True,
        )
    )
    assert blocked["decision"] == "uncertain"
    assert blocked["uncertain_key"] == key

    # Calling complete on an already-unresolved key is refused (not in flight).
    late_complete = subprocess.run(
        [
            "node",
            "publication/cli.js",
            "complete",
            "--key",
            key,
            "--run-id",
            "201",
            "--outcome",
            "not-published",
            "--binding",
            "none",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert late_complete.returncode != 0
    assert "not in flight" in late_complete.stderr

    # Explicit readmission clears the unresolved hold.
    readmitted = json.loads(
        subprocess.check_output(
            [
                "node",
                "publication/cli.js",
                "admit",
                "--event-name",
                "workflow_dispatch",
                "--event-path",
                str(event_path),
                "--run-id",
                "203",
                "--run-attempt",
                "1",
                "--readmit",
                "true",
            ],
            cwd=repo,
            text=True,
        )
    )
    assert readmitted["decision"] == "admitted"
    assert readmitted["admission_key"] == "run:203"


def test_record_outcome_step_preserves_loader_env_and_strips_token_for_resolver(
    tmp_path, monkeypatch
):
    repo, remote, revision = _init_admission_workspace(tmp_path)
    required_lib_dir = "/fixture/hosted-python/3.11/lib"
    existing_ld = os.environ.get("LD_LIBRARY_PATH", "")
    ld_value = (
        f"{existing_ld}{os.pathsep}{required_lib_dir}"
        if existing_ld
        else required_lib_dir
    )
    monkeypatch.setenv("LD_LIBRARY_PATH", ld_value)

    # Simulate a dynamically-linked hosted CPython that cannot start without
    # LD_LIBRARY_PATH and verify the admission token is unset for the resolver.
    (repo / ".venv").unlink()
    (repo / ".venv" / "bin").mkdir(parents=True)
    shim = repo / ".venv" / "bin" / "python"
    real_python = REPO_ROOT / ".venv" / "bin" / "python"
    shim.write_text(
        "#!/bin/sh\n"
        'case ":${LD_LIBRARY_PATH:-}:" in\n'
        f"  *:{required_lib_dir}:*) ;;\n"
        '  *) echo "missing LD_LIBRARY_PATH" >&2; exit 127 ;;\n'
        "esac\n"
        'if [ -n "${SENTRYINSIGHT_ADMISSION_GITHUB_TOKEN:-}" ]; then\n'
        '  echo "admission token leaked to resolver" >&2\n'
        "  exit 126\n"
        "fi\n"
        f'exec "{real_python}" "$@"\n'
    )
    shim.chmod(0o700)

    event_path = tmp_path / "event.json"
    event_path.write_text("{}")
    admit = json.loads(
        subprocess.check_output(
            [
                "node",
                "publication/cli.js",
                "admit",
                "--event-name",
                "schedule",
                "--event-path",
                str(event_path),
                "--run-id",
                "302",
                "--run-attempt",
                "1",
            ],
            cwd=repo,
            text=True,
        )
    )
    key = admit["admission_key"]
    subprocess.run(
        ["node", "publication/cli.js", "invoked", "--key", key, "--run-id", "302"],
        cwd=repo,
        check=True,
        stdout=subprocess.DEVNULL,
    )

    runner_temp = tmp_path / "runner-temp"
    exported = runner_temp / "failure-diagnostics" / "outcome.json"
    write_receipt(
        exported,
        _receipt_for(
            environ={
                "GITHUB_RUN_ID": "302",
                "GITHUB_RUN_ATTEMPT": "1",
                "SENTRYINSIGHT_ADMISSION_KEY": key,
                "SENTRYINSIGHT_SOURCE_REVISION": revision,
            }
        ),
    )

    github_output = tmp_path / "github-output"
    completed = _run_record_outcome_step(
        repo=repo,
        runner_temp=runner_temp,
        github_output=github_output,
        admission_key=key,
        run_id="302",
        source_revision=revision,
        generate_outcome="failure",
    )
    assert completed.returncode == 0 and completed.stderr == "", completed.stderr
    assert "outcome=not-published" in github_output.read_text().splitlines()
    records = _read_admission_records(remote)
    assert any(
        record.get("admission_key") == key
        and record.get("stage") == "completed"
        and record.get("outcome") == "not-published"
        for record in records
    )
