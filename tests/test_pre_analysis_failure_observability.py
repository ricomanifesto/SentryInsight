"""Pre-analysis failure observability and multi-CVE scoping performance tests."""

from __future__ import annotations

import asyncio
import importlib
import logging
import time

import pytest

from scripts.export_failure_receipt import append_step_summary, format_attempts_summary
from src.core.derivations import derivation_scope
from src.core.failure_receipt import make_receipt, validate_receipt
from src.core.finding_evidence import (
    BOUNDARY,
    DetailSpan,
    _partition_content_spans,
    build_finding_detail_context,
    collect_affected_version_constraints,
)
from src.core.publication_transaction import PublicationError
from src.core.reporting import build_reporting_catalog
from src.core.source_review import SourceReviewError, prepare_source_review
from src.core.version_references import _scopes, _unaccounted_version_evidence
from src.services.source_tables import render_source_table


def _load_workflow():
    import src.core.workflow as workflow

    return importlib.reload(workflow)


def _article(
    content: str = "CANARY_SOURCE_BODY active exploitation details.",
    *,
    title: str = "CANARY_ARTICLE_TITLE advisory",
    link: str = "https://example.test/canary-secret-url",
) -> dict:
    return {
        "title": title,
        "source": "Synthetic Publisher",
        "link": link,
        "content": content,
        "content_kind": "article",
    }


def _workflow_state(tmp_path, articles: list[dict], **config_extra) -> dict:
    return {
        "articles": articles,
        "filtered_articles": articles,
        "analysis_results": {},
        "status": "started",
        "config": {"output_path": str(tmp_path / "index.md"), **config_extra},
    }


def _opaque_multi_cve_article(cve_count: int = 600) -> dict:
    rows: list[list[str]] = [["CVE", "Component", "Severity", "Notes"]]
    for index in range(1, cve_count):
        rows.append(
            [
                f"CVE-2026-{10000 + index:05d}",
                "Kernel Component",
                "Important",
                "Elevation of Privilege",
            ]
        )
    # Place version-bearing text in the final row so every scope must scan all
    # preceding opaque cells before finding unaccounted version evidence.
    rows.append(
        [
            f"CVE-2026-{10000 + cve_count:05d}",
            "Server Component",
            "Important",
            "Affects Server 2.4.1",
        ]
    )
    table = render_source_table(rows, opaque=True)
    return _article(
        content=f"Monthly security rollup table.\n\n{table}",
        title="Monthly Security Rollup",
        link="https://example.test/monthly-rollup",
    )


# --- 1. Bounded error logging in filter_articles -----------------------------


def test_filter_articles_logs_sanitized_source_review_error(
    tmp_path, monkeypatch, caplog
):
    workflow = _load_workflow()
    monkeypatch.setattr(workflow, "filter_exploitation_articles", lambda items: items)

    def fail_review(*_args, **_kwargs):
        raise SourceReviewError("review_packet_size_limit_exceeded")

    monkeypatch.setattr(workflow, "prepare_source_review", fail_review)

    with caplog.at_level(logging.ERROR, logger=workflow.logger.name):
        result = asyncio.run(
            workflow.filter_articles(_workflow_state(tmp_path, [_article()]))
        )

    assert result["status"] == "failed"
    assert result["failure_diagnostic"]["stage"] == "source_review"
    assert result["failure_diagnostic"]["codes"] == [
        "review_packet_size_limit_exceeded"
    ]
    error_messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.ERROR
    ]
    assert any(
        "source_review" in msg and "review_packet_size_limit_exceeded" in msg
        for msg in error_messages
    ), f"Expected sanitized ERROR log, got: {error_messages}"
    assert "CANARY_" not in caplog.text
    assert "canary-secret-url" not in caplog.text


@pytest.mark.parametrize(
    ("fault", "expected_stage", "expected_code"),
    [
        (
            "publication_main",
            "site_publication",
            "publication_recovery_required",
        ),
        (
            "os_main",
            "source_review",
            "review_packet_write_failed",
        ),
        (
            "untrusted_review_code",
            "source_review",
            "unclassified_validation_failure",
        ),
        (
            "publication_pretriage",
            "site_publication",
            "publication_recovery_required",
        ),
        (
            "os_pretriage",
            "source_review",
            "review_packet_write_failed",
        ),
    ],
)
def test_filter_articles_logs_sanitized_errors_across_both_except_blocks(
    tmp_path, monkeypatch, caplog, fault, expected_stage, expected_code
):
    workflow = _load_workflow()
    monkeypatch.setattr(workflow, "filter_exploitation_articles", lambda items: items)
    article = _article()
    state = _workflow_state(tmp_path, [article])

    if fault in {"publication_pretriage", "os_pretriage"}:
        from src.core.content_fingerprint import (
            compute_articles_fingerprint,
            write_stored_fingerprint,
        )

        state["config"]["triage"] = {"mode": "enabled"}
        fp_path = str(tmp_path / ".sentryinsight-articles-fingerprint")
        write_stored_fingerprint(
            "a" * 64,
            fp_path,
            pretriage_fingerprint=compute_articles_fingerprint([article]),
        )
        if fault == "publication_pretriage":
            monkeypatch.setattr(
                workflow,
                "ensure_no_pending_publication",
                lambda *_: (_ for _ in ()).throw(
                    PublicationError("publication_recovery_required")
                ),
            )
        else:
            monkeypatch.setattr(
                workflow,
                "read_stored_fingerprint",
                lambda *_: (_ for _ in ()).throw(OSError("CANARY_OS_SECRET")),
            )
    elif fault == "publication_main":
        monkeypatch.setattr(
            workflow,
            "ensure_no_pending_publication",
            lambda *_: (_ for _ in ()).throw(
                PublicationError("publication_recovery_required")
            ),
        )
    elif fault == "os_main":
        monkeypatch.setattr(
            workflow,
            "write_review_packet",
            lambda *_: (_ for _ in ()).throw(OSError("CANARY_OS_SECRET")),
        )
    else:
        monkeypatch.setattr(
            workflow,
            "prepare_source_review",
            lambda *_, **__: (_ for _ in ()).throw(
                SourceReviewError("CANARY_UNTRUSTED_CODE")
            ),
        )

    with caplog.at_level(logging.ERROR, logger=workflow.logger.name):
        result = asyncio.run(workflow.filter_articles(state))

    assert result["status"] == "failed"
    assert result["failure_diagnostic"]["stage"] == expected_stage
    assert result["failure_diagnostic"]["codes"] == [expected_code]
    error_messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.ERROR
    ]
    assert any(
        expected_stage in msg and expected_code in msg for msg in error_messages
    ), f"Expected sanitized ERROR log, got: {error_messages}"
    assert "CANARY_" not in caplog.text
    assert "canary-secret-url" not in caplog.text


# --- 2. Pre-attempt failure diagnostics in GITHUB_STEP_SUMMARY -----------------


def test_format_attempts_summary_renders_pre_attempt_source_review_failure():
    receipt = make_receipt(
        {
            "status": "failed",
            "failure": {
                "stage": "source_review",
                "codes": ["review_packet_size_limit_exceeded"],
            },
        },
        request={"state": "not_sent", "attempts": 0, "limit": 3},
        environ={},
    )
    assert validate_receipt(receipt) == receipt
    summary = format_attempts_summary(receipt)
    assert "### Generation Outcome" in summary
    assert "`failed`" in summary
    assert "`source_review`" in summary
    assert "`review_packet_size_limit_exceeded`" in summary
    assert "`repair_required`" in summary
    assert "`validation_or_configuration_failed`" in summary
    assert "### Generation Attempts" not in summary


def test_append_step_summary_writes_pre_attempt_failure_to_github_step_summary(
    tmp_path, monkeypatch
):
    summary_file = tmp_path / "step-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    receipt = make_receipt(
        {
            "status": "failed",
            "failure": {
                "stage": "source_review",
                "codes": ["review_packet_size_limit_exceeded"],
            },
        },
        request={"state": "not_sent", "attempts": 0, "limit": 3},
        environ={},
    )
    append_step_summary(receipt)
    written = summary_file.read_text(encoding="utf-8")
    assert "### Generation Outcome" in written
    assert "`source_review`" in written
    assert "`review_packet_size_limit_exceeded`" in written
    assert "`repair_required`" in written


@pytest.mark.parametrize(
    "status",
    [
        "completed",
        "completed_unchanged",
        "completed_with_warnings",
        "review_required",
    ],
)
def test_format_attempts_summary_returns_empty_for_clean_no_attempt_completions(
    tmp_path, monkeypatch, status
):
    summary_file = tmp_path / "step-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    receipt = make_receipt(
        {"status": status, "report_generated": status == "completed"},
        request={"state": "not_sent", "attempts": 0, "limit": 3},
        environ={},
    )
    assert receipt["diagnostic"] is None
    assert format_attempts_summary(receipt) == ""
    append_step_summary(receipt)
    assert not summary_file.exists()


def test_format_attempts_summary_sanitizes_untrusted_pre_attempt_fields():
    untrusted_receipt = {
        "status": "CANARY_STATUS",
        "diagnostic": {
            "stage": "CANARY_STAGE",
            "codes": ["CANARY_CODE"],
            "message": "CANARY_MESSAGE",
            "markdown_excerpt": "CANARY_EXCERPT",
        },
        "retry": {
            "action": "CANARY_ACTION",
            "reason": "CANARY_REASON",
        },
        "attempts": [],
        "dropped_findings": [],
    }
    summary = format_attempts_summary(untrusted_receipt)
    assert "### Generation Outcome" in summary
    assert "`unknown_validation_stage`" in summary
    assert "`unclassified_validation_failure`" in summary
    assert "CANARY_" not in summary

    # status == "failed" with diagnostic=None still surfaces a bounded outcome.
    failed_without_diag = {
        "status": "failed",
        "diagnostic": None,
        "retry": {"action": "reconcile", "reason": "unclassified_failure"},
        "attempts": [],
        "dropped_findings": [],
    }
    fallback_summary = format_attempts_summary(failed_without_diag)
    assert "### Generation Outcome" in fallback_summary
    assert "`failed`" in fallback_summary
    assert "`unknown_validation_stage`" in fallback_summary
    assert "`unclassified_validation_failure`" in fallback_summary
    assert "`reconcile`" in fallback_summary


def test_format_attempts_summary_preserves_attempts_and_dropped_findings_tables():
    receipt = make_receipt(
        {
            "status": "completed",
            "report_generated": True,
            "repair_attempts": [
                {
                    "attempt": 1,
                    "kind": "original",
                    "failure_class": "repairable",
                    "rule": "invalid_triage_value",
                    "finding_index": 2,
                    "field": "Severity",
                    "outcome": "rejected",
                    "request_sha256": "b" * 64,
                },
                {
                    "attempt": 2,
                    "kind": "drop_finding",
                    "failure_class": "repairable",
                    "rule": "invalid_triage_value",
                    "finding_index": 2,
                    "field": "Severity",
                    "outcome": "dropped_and_validated",
                    "request_sha256": None,
                },
            ],
            "dropped_findings": [
                {
                    "finding_index": 2,
                    "rule": "invalid_triage_value",
                    "field": "Severity",
                    "repair_attempts": 3,
                }
            ],
        },
        environ={},
    )
    summary = format_attempts_summary(receipt)
    assert "### Generation Attempts" in summary
    assert (
        "| 1 | `original` | `repairable` | `invalid_triage_value` | 2 | `Severity` | `rejected` |"
        in summary
    )
    assert "#### Degraded Findings Omitted" in summary
    assert (
        "- Finding #2: `invalid_triage_value` on `Severity` after 3 repair attempt(s)"
        in summary
    )


# --- 3. Multi-CVE opaque-table scoping performance and boundary resets -------


def test_boundary_span_resets_list_state_and_range_target():
    # Active list followed by BOUNDARY must not absorb a subsequent range
    # continuation or version entry across the boundary.
    spans = [
        DetailSpan("Affected versions: Gateway 2.0", "body", ("Affected Versions",)),
        BOUNDARY,
        DetailSpan("and earlier", "body"),
        DetailSpan("Gateway 3.0", "body"),
    ]
    included, excluded, known_list = collect_affected_version_constraints(spans)
    assert included == ["Gateway 2.0"]
    assert excluded == []
    assert known_list is True

    # Heading cues still initiate a list on following body spans.
    heading_spans = [
        DetailSpan("Affected Versions", "heading"),
        DetailSpan("Gateway 2.1", "body"),
        BOUNDARY,
        DetailSpan("Gateway 9.9", "body"),
    ]
    h_included, h_excluded, h_known = collect_affected_version_constraints(
        heading_spans
    )
    assert h_included == ["Gateway 2.1"]
    assert h_excluded == []
    assert h_known is True

    # A pending cue followed by BOUNDARY must reset pending state.
    pending_spans = [
        DetailSpan(
            "Customers should install updates on affected systems.",
            "body",
        ),
        BOUNDARY,
        DetailSpan("Gateway 4.2", "body"),
    ]
    p_included, p_excluded, p_known = collect_affected_version_constraints(
        pending_spans
    )
    assert p_included == []
    assert p_excluded == []
    assert p_known is False


def test_partition_content_spans_keeps_evidence_errors_uncached():
    from src.core.finding_evidence import EvidenceError

    ambiguous = "Install the patch for CVE-2026-1111.\n" "See also CVE-2026-2222."
    _partition_content_spans.cache_clear()
    for _ in range(2):
        with pytest.raises(EvidenceError) as caught:
            _partition_content_spans(ambiguous, ("CVE-2026-1111",))
        assert caught.value.code == "ambiguous_recommendation_scope"
    assert _partition_content_spans.cache_info().hits == 0


# Measure the production path without line tracing. The five-second bound
# and all cache, scope and evidence assertions still run under pytest-cov.
@pytest.mark.no_cover
@pytest.mark.wall_clock
def test_multi_hundred_cve_opaque_table_scoping_is_fast_and_cache_stable():
    cve_count = 600
    article = _opaque_multi_cve_article(cve_count)
    catalog = build_reporting_catalog([article])
    _partition_content_spans.cache_clear()
    clear_unaccounted = getattr(_unaccounted_version_evidence, "cache_clear", None)
    if clear_unaccounted is not None:
        clear_unaccounted()

    start = time.perf_counter()
    with derivation_scope():
        detail_context = build_finding_detail_context(catalog)
        scopes = _scopes(catalog, detail_context)
        plan = prepare_source_review([article])
    elapsed = time.perf_counter() - start

    cache_info = _partition_content_spans.cache_info()
    unaccounted_info = _unaccounted_version_evidence.cache_info()
    assert elapsed < 5.0, f"600-CVE opaque-table scoping took {elapsed:.2f}s"
    assert cache_info.hits >= cve_count, f"Expected cache reuse, got {cache_info}"
    assert (
        unaccounted_info.hits > 0
    ), f"Expected unaccounted cache reuse, got {unaccounted_info}"
    assert len(detail_context) == cve_count
    assert len(scopes) == cve_count
    assert len(plan.packet["scopes"]) == 1
    assert plan.packet["sources"][0]["state"] == "source_rejected"
    assert "source_cve_limit_exceeded" in plan.packet["sources"][0]["reason_codes"]
    assert plan.packet["scopes"][0]["state"] == "blocked"
    assert "source_cve_limit_exceeded" in plan.packet["scopes"][0]["reason_codes"]
    for index, scope in enumerate(scopes, start=1):
        assert scope.cves == (f"CVE-2026-{10000 + index:05d}",)
        assert scope.blocked is True
        assert scope.constraints == ()
        assert scope.failure_reasons == ("unowned_version_evidence",)
