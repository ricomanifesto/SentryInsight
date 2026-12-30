"""Fresh generation cannot silently union contradictory finding identities."""

import asyncio
from itertools import product
import json

import pytest

from src.core.finding_evidence import EvidenceError, grounding_failure_diagnostic
from src.core.report_artifact import parse_report_artifact
from src.core.reviewed_report import (
    _validate_finding_identities,
    resolve_reviewed_analysis,
)
from src.core.validation_diagnostics import validation_diagnostic
from test_reviewed_report import prepared_result
from test_version_references import source

A = "CVE-2026-1234"
B = "CVE-2026-5678"


def candidate(title, explicit):
    result = prepared_result([source(f"{A} and {B} are described.")])
    result["exploitation_report"] = (
        result["exploitation_report"]
        .replace("### Synthetic campaign", f"### Gateway flaw ({title})")
        .replace("- **Reporting**:", f"- **CVE IDs**: {explicit}\n- **Reporting**:")
    )
    return result


@pytest.mark.parametrize("advisory", [False, True])
@pytest.mark.parametrize("heading", [A, "CVE&#45;2026&#45;1234", "CVE-**2026**-1234"])
def test_mismatch_blocks_before_version_resolution(advisory, heading, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Contradictory identity must fail before resolving versions")

    monkeypatch.setattr(
        "src.core.reviewed_report.resolve_analysis_version_references", forbidden
    )
    with pytest.raises(EvidenceError) as caught:
        resolve_reviewed_analysis(candidate(heading, B), advisory=advisory)
    assert caught.value.code == "finding_cve_identity_mismatch"
    diagnostic = validation_diagnostic("reporting_identity", caught.value)
    assert diagnostic["codes"] == ["finding_cve_identity_mismatch"]
    assert diagnostic["field"] == "CVE IDs"
    assert diagnostic["finding_index"] == 1


@pytest.mark.parametrize("advisory", [False, True])
@pytest.mark.parametrize("heading", [A, f"{A} and {B}"])
def test_valid_combined_scope_can_name_one_or_all_members(advisory, heading):
    report = resolve_reviewed_analysis(
        candidate(heading, f"{A}, {B}"), advisory=advisory
    )
    assert set(parse_report_artifact(report.source).findings[0].cve_ids) == {A, B}


@pytest.mark.parametrize(
    ("heading", "field", "field_cves", "shape"),
    [
        (A, f"- **CVE IDs**: {B}\n", [B], "ids_only"),
        (f"{A} and {B}", f"- **CVE IDs**: {A}\n", [A], "ids_only"),
        (f"{A} and {B}", f"- **CVE IDs**: {A}/5678\n", [A], "ids_with_other_text"),
        (A, "- **CVE IDs**: PRIVATE\n", [], "text_without_ids"),
        (A, "- **CVE IDs**:\n", [], "empty"),
        (A, "", [], "missing"),
        (A, f"- **CVE IDs**: {A}\n- **CVE IDs**: {B}\n", [A, B], "repeated"),
        (A, f"- **CVE IDs**: {A.replace('-', chr(0x2011))}\n", [], "unusual_hyphen"),
        # A dash that separates words is not a badly written ID.
        (A, f"- **CVE IDs**: {B} \u2013 PRIVATE\n", [B], "ids_with_other_text"),
        (
            f"{A} and {B}",
            f"- **CVE IDs**:\n  - {A}\n  - {B}\n",
            [A],
            "ids_on_following_lines",
        ),
        (
            f"{A} and {B}",
            f"- **CVE IDs**: {A},\n  {B}\n",
            [A],
            "ids_on_following_lines",
        ),
        (
            f"{A} and {B}",
            f"- **CVE IDs**:\n  - {A}\n  - {B}\n".replace("-2026-", "\u20112026\u2011"),
            [],
            "unusual_hyphen",
        ),
        (
            f"{A} and {B}",
            f"- **CVE IDs**: {A}\n  - {B.replace('-', chr(0x2011))}\n",
            [A],
            "unusual_hyphen",
        ),
        (f"{A} and CVE-2026-9999", f"- **CVE IDs**: {A}, {B}\n", [A, B], "ids_only"),
        # The check skips blank lines before a value.
        (A, f"- **CVE IDs**:\n\n  {B}\n", [B], "ids_on_following_lines"),
        (A, f"- **CVE IDs**:\n\n  - {B}\n", [B], "ids_on_following_lines"),
        # The check reads a field directly below an empty one as its value.
        (A, f"- **Notes**:\n- **CVE IDs**: {A}\n", [], "missing"),
        # Two fragments in repeated fields are not one ID.
        (A, "- **CVE IDs**: CVE-2026\n- **CVE IDs**: 9999\n", [], "repeated"),
        ("PRIVATE", f"- **CVE IDs**: {A}\n- **CVE IDs**: {B}\n", [A, B], "repeated"),
        # IDs in the next field or a later paragraph are not part of this one.
        (A, f"- **CVE IDs**: {B}\n- **Notes**: {A}\n", [B], "ids_only"),
        (A, f"- **CVE IDs**: {B}\n\n{A} PRIVATE\n\n", [B], "ids_only"),
    ],
)
def test_mismatch_diagnostic_separates_heading_and_field(
    heading, field, field_cves, shape
):
    result = candidate(heading, "unused")
    result["exploitation_report"] = result["exploitation_report"].replace(
        "- **CVE IDs**: unused\n", field
    )
    with pytest.raises(EvidenceError) as caught:
        resolve_reviewed_analysis(result)
    diagnostic = grounding_failure_diagnostic("PRIVATE", {}, caught.value)
    assert diagnostic["code"] == "finding_cve_identity_mismatch"
    assert diagnostic["heading_cves"] == [
        cve for cve in (A, B, "CVE-2026-9999") if cve in heading
    ]
    assert diagnostic["field_cves"] == field_cves
    assert diagnostic["cve_field_shape"] == shape
    assert "PRIVATE" not in json.dumps(diagnostic)


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Gateway flaw (CVE&#45;2026&#45;1234)", [A]),
        (f"[Gateway flaw ({A})](https://example.test/{B})", [A, B]),
    ],
)
def test_mismatch_diagnostic_lists_encoded_and_hidden_heading_ids(title, expected):
    result = candidate(A, "none")
    result["exploitation_report"] = result["exploitation_report"].replace(
        f"Gateway flaw ({A})", title
    )
    with pytest.raises(EvidenceError) as caught:
        resolve_reviewed_analysis(result)
    diagnostic = grounding_failure_diagnostic("", {}, caught.value)
    assert diagnostic["heading_cves"] == expected


def test_field_shape_never_contradicts_the_logged_field_ids():
    values = ["", A, f"{A}, {B}", f"{A}/5678", "none", A.replace("-", "\u2011")]
    fields = [
        f"{above}- **CVE IDs**:{gap}{value}{below}\n"
        for above, gap, value, below in product(
            ["", "- **Notes**:\n", f"- **CVE IDs**: {B}\n"],
            ["", " ", "\n  - ", "\n\n  ", " \n\n  - "],
            values,
            ["", f"\n  - {B}", f"\n\n{B}", f"\n- **Notes**: {B}", "\n  - none"],
        )
    ]
    seen = set()
    for field in fields:
        report = (
            "## Active Exploitation Details\n\n### Gateway flaw (CVE-2026-9999)\n"
            f"{field}- **Reporting**: source\n"
        )
        with pytest.raises(EvidenceError) as caught:
            _validate_finding_identities(report)
        shape = caught.value.cve_field_shape
        seen.add(shape)
        if shape in {"ids_only", "ids_with_other_text"}:
            assert caught.value.field_cves, field
        if shape in {"missing", "empty", "text_without_ids"}:
            assert not caught.value.field_cves, field
    assert len(seen) == 8


def test_field_at_the_very_end_of_a_report_can_be_empty():
    with pytest.raises(EvidenceError) as caught:
        _validate_finding_identities(
            f"## Active Exploitation Details\n\n### Gateway flaw ({A})\n- **CVE IDs**:"
        )
    assert caught.value.cve_field_shape == "empty"


def test_mismatch_diagnostic_bounds_both_id_lists():
    many = [f"CVE-2026-{number}" for number in range(1000, 1040)]
    oversized = "CVE-2026-" + "1" * 80
    result = candidate(
        " ".join([oversized, *many]),
        ", ".join([oversized, *many[1:]]),
    )
    with pytest.raises(EvidenceError) as caught:
        resolve_reviewed_analysis(result)
    diagnostic = grounding_failure_diagnostic("", {}, caught.value)
    assert diagnostic["heading_cves"] == many[:32]
    assert diagnostic["field_cves"] == many[1:33]


def test_other_rejections_log_no_heading_or_field_ids():
    diagnostic = grounding_failure_diagnostic("", {}, EvidenceError("rejected"))
    assert not {"heading_cves", "field_cves", "cve_field_shape"} & diagnostic.keys()


def test_historical_artifact_parser_keeps_legacy_identity_compatibility():
    valid = resolve_reviewed_analysis(candidate(A, A))
    historical = valid.source.replace(f"**CVE IDs**: {A}", f"**CVE IDs**: {B}")
    assert parse_report_artifact(historical).findings


@pytest.mark.parametrize("advisory", [False, True])
def test_link_destination_cannot_add_a_hidden_heading_identity(advisory):
    result = candidate(A, A)
    result["exploitation_report"] = result["exploitation_report"].replace(
        f"Gateway flaw ({A})", f"[Gateway flaw ({A})](https://example.test/{B})"
    )
    with pytest.raises(EvidenceError, match="identity disagree"):
        resolve_reviewed_analysis(result, advisory=advisory)


@pytest.mark.parametrize("advisory", [False, True])
@pytest.mark.parametrize("mutation", ["missing", "duplicate"])
def test_heading_identity_requires_one_explicit_field(advisory, mutation):
    result = candidate(A, A)
    field = f"- **CVE IDs**: {A}\n"
    result["exploitation_report"] = result["exploitation_report"].replace(
        field, "" if mutation == "missing" else field + field
    )
    with pytest.raises(EvidenceError, match="identity disagree"):
        resolve_reviewed_analysis(result, advisory=advisory)


@pytest.mark.parametrize("advisory", [False, True])
def test_identity_failure_preserves_the_last_report_and_fingerprint(
    advisory, tmp_path, caplog
):
    from src.core.source_review import (
        PLAN_KEY,
        digest,
        prepare_source_review,
        review_articles,
    )
    from test_workflow_guards import import_workflow_with_stubs

    articles = [source(f"{A} and {B} are described.")]
    plan = prepare_source_review(articles, advisory=advisory)
    result = candidate(A, B)
    result[PLAN_KEY] = plan.packet
    output = tmp_path / "index.md"
    output.write_text("LAST VALID REPORT")
    fingerprint = tmp_path / ".sentryinsight-articles-fingerprint"
    fingerprint.write_text("LAST VALID FINGERPRINT")
    workflow = import_workflow_with_stubs()
    state = {
        "analysis_results": result,
        "filtered_articles": review_articles(plan, eligible_only=False),
        PLAN_KEY: plan.packet,
        "articles_fingerprint": digest(
            {"generation_schema": 5, "plan_id": plan.packet["plan_id"]}
        ),
        "config": {
            "output_path": str(output),
            "analysis": {"grounding": "advisory" if advisory else "strict"},
        },
        "status": "started",
    }
    failed = asyncio.run(workflow.generate_report(state))
    assert failed["status"] == "failed"
    assert failed["failure"]["codes"] == ["finding_cve_identity_mismatch"]
    assert failed["failure"]["field"] == "CVE IDs"
    assert failed["failure"]["stage"] == "reporting_identity"
    # The receipt keeps its fixed labels; only the log separates the IDs.
    assert failed["failure_diagnostic"] == {
        "schema_version": 1,
        "stage": "reporting_identity",
        "codes": ["finding_cve_identity_mismatch"],
        "field": "CVE IDs",
        "finding_index": 1,
        "issues_truncated": False,
        "expected": True,
        "observed": False,
    }
    [message] = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Report grounding failed: ")
    ]
    logged = json.loads(message.split(": ", 1)[1])
    assert (logged["heading_cves"], logged["field_cves"]) == ([A], [B])
    assert logged["cve_field_shape"] == "ids_only"
    assert output.read_text() == "LAST VALID REPORT"
    assert fingerprint.read_text() == "LAST VALID FINGERPRINT"
    assert not (tmp_path / "reports").exists()
