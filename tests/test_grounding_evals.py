import asyncio
from copy import deepcopy

import pytest

from evals.grounding.dataset import load_cases
from evals.grounding.grading import grade_report
from evals.grounding.runner import run_evaluation


def test_frozen_cases_have_reviewed_answers_and_a_holdout():
    cases = load_cases()
    assert len(cases) == 12
    assert sum(case.split == "holdout" for case in cases) == 4
    for case in cases:
        assert case.expected.review_status == "independent_review"


def test_reference_outputs_pass_and_corruptions_fail_independent_grader():
    for case in load_cases():
        report = case.reference_report
        assert all(grade_report(case, report).values()), case.name
        expected_status = case.expected.findings[0].status
        bad_status = "active" if expected_status != "active" else "not_observed"
        corrupt = report.replace(
            f"**Exploitation Status**: {expected_status}",
            f"**Exploitation Status**: {bad_status}",
            1,
        )
        assert not grade_report(case, corrupt)["exploitation_status"]
        assert not grade_report(case, "")["finding_coverage"]
        assert not grade_report(case, report + "\nCVE-2026-99999")["cve_ownership"]


def test_duplicate_fields_and_missing_findings_cannot_pass():
    case = load_cases()[0]
    report = case.reference_report
    duplicate = report.replace(
        "- **Exploitation Status**:",
        "- **Exploitation Status**: active\n- **Exploitation Status**:",
    )
    assert not grade_report(case, duplicate)["well_formed"]
    assert not all(grade_report(case, report.split("###")[0]).values())


def test_frozen_source_checksums_detect_tampering(tmp_path):
    import json
    from evals.grounding.dataset import DATA_DIR

    for name in ["sources.json", "answers.json"]:
        (tmp_path / name).write_bytes((DATA_DIR / name).read_bytes())
    sources = json.loads((tmp_path / "sources.json").read_text())
    sources["cases"][0]["articles"][0]["content"] += " changed"
    (tmp_path / "sources.json").write_text(json.dumps(sources))
    with pytest.raises(ValueError, match="digest"):
        load_cases(tmp_path)


def test_trial_accounting_separates_errors_and_preserves_prompt_boundary(tmp_path):
    cases = load_cases()[:2]
    seen = []

    async def task(inputs):
        seen.append(deepcopy(inputs.model_dump()))
        if inputs.name == cases[0].name:
            raise TimeoutError("private transport details")
        return cases[1].reference_report

    summary = asyncio.run(
        run_evaluation(
            cases,
            task=task,
            output=tmp_path / "run",
            repetitions=3,
            concurrency=2,
        )
    )
    assert summary["planned"] == summary["recorded"] == 12
    assert summary["execution_errors"] == 6
    assert summary["completed"] == 6
    assert all(
        "expected" not in item and "reference_report" not in item for item in seen
    )
    assert (
        "private transport details"
        not in (tmp_path / "run" / "trials.jsonl").read_text()
    )
    with pytest.raises(FileExistsError):
        asyncio.run(run_evaluation(cases, task=task, output=tmp_path / "run"))


def test_both_prompt_variants_get_the_same_sources(tmp_path):
    cases = load_cases()
    seen = {}

    async def task(inputs):
        seen[inputs.name, inputs.repetition, inputs.variant] = inputs.articles
        return "report"

    asyncio.run(
        run_evaluation(cases, task=task, output=tmp_path / "run", repetitions=2)
    )
    assert len(seen) == len(cases) * 2 * 2
    for case in cases:
        for repetition in (1, 2):
            for variant in ("baseline", "checklist"):
                sources = seen[case.name, repetition, variant]
                assert sources == case.articles, (case.name, repetition, variant)


@pytest.mark.parametrize(
    ("label", "metric"),
    [
        ("Affected Versions", "affected_versions"),
        ("Exceptions", "exceptions"),
        ("Recommended Actions", "recommendations"),
        ("Vendor Links", "vendor_links"),
        ("Reporting", "citations"),
    ],
)
def test_each_field_rejects_fabrication_and_omission(label, metric):
    import re

    for case in load_cases():
        pattern = rf"(?m)^- \*\*{label}\*\*: [^\n]*"
        corrupt = re.sub(
            pattern, f"- **{label}**: fabricated value", case.reference_report, count=1
        )
        assert not grade_report(case, corrupt)[metric]
        missing = re.sub(pattern, "", case.reference_report, count=1)
        assert not grade_report(case, missing)["well_formed"]


def test_summary_counts_each_kind_of_gate_disagreement(tmp_path):
    cases = {case.name: case for case in load_cases()}
    agreed = cases["direct-active"]
    # The gate accepts an extra unowned CVE that the field checks reject.
    accepted = [cases["likelihood-only"], cases["conditional-exploitation"]]
    # The gate rejects a promotion line that the field checks do not look at.
    rejected = cases["qualified-recommendation"]
    # Both reject this one, so it is not a disagreement.
    both_reject = cases["source-instruction"]
    reports = {
        agreed.name: agreed.reference_report,
        rejected.name: rejected.reference_report + "\n[Virtual Event] Summit\n",
        both_reject.name: both_reject.reference_report
        + "\n[Virtual Event] Summit\nCVE-2026-99999",
        **{case.name: case.reference_report + "\nCVE-2026-99999" for case in accepted},
    }

    async def task(inputs):
        return reports[inputs.name]

    summary = asyncio.run(
        run_evaluation(
            [agreed, *accepted, rejected, both_reject],
            task=task,
            output=tmp_path / "run",
            repetitions=1,
            variants=("baseline",),
        )
    )
    assert summary["completed"] == 5
    assert summary["field_pass_trials"] == 2
    assert summary["gate_acceptance_disagreements"] == 2
    assert summary["gate_rejection_disagreements"] == 1


def test_run_records_source_bytes_and_configuration(tmp_path):
    import json

    case = load_cases()[0]

    async def task(inputs):
        return case.reference_report

    asyncio.run(
        run_evaluation([case], task=task, output=tmp_path / "run", repetitions=1)
    )
    manifest = json.loads((tmp_path / "run" / "manifest.json").read_text())
    assert manifest["source_files"]["src/core/analyze.py"]
    assert manifest["source_files"]["evals/grounding/grading.py"]
    assert isinstance(manifest["working_tree_dirty"], bool)


def test_model_task_sends_only_neutral_sources_and_enforces_call_budget(
    monkeypatch, tmp_path
):
    import json
    from evals.grounding.model_task import (
        FreeModelClient,
        ModelTask,
        ModelRunError,
        CHECKLIST,
    )

    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-test-key")
    monkeypatch.delenv("SENTRYINSIGHT_MODEL", raising=False)
    seen = []
    selected = []

    async def generate(self, **kwargs):
        seen.append(kwargs)
        context = json.loads(
            kwargs["user_prompt"]
            .split("BEGIN AFFECTED VERSION REFERENCES\n", 1)[1]
            .split("\nEND AFFECTED VERSION REFERENCES", 1)[0]
        )
        scope = context[0]
        selected.extend(scope["constraints"])
        versions = (
            "; ".join(item["id"] for item in selected)
            or "Not stated in supplied sources."
        )
        return case.reference_report.replace(
            "**Affected Versions**: " + case.expected.findings[0].affected_versions,
            "**Affected Versions**: " + versions,
        )

    monkeypatch.setattr(FreeModelClient, "generate", generate)
    task = ModelTask(
        model="openrouter/example/model:free",
        receipts=tmp_path / "receipts.jsonl",
        max_requests=1,
    )
    case = load_cases()[0]
    result = asyncio.run(task(case.task_input("checklist")))
    assert "version-" not in result
    assert all(item["text"] in result for item in selected)
    prompt = seen[0]["user_prompt"]
    assert case.articles[0].content in prompt
    assert case.name not in prompt
    assert case.category not in prompt
    assert case.expected.rationale not in prompt
    assert "reference_report" not in prompt and CHECKLIST not in prompt
    with pytest.raises(ModelRunError, match="limit"):
        asyncio.run(task(case.task_input("baseline")))
    assert len(seen) == 1


def test_the_model_is_sent_the_same_sources_for_both_variants(monkeypatch, tmp_path):
    import httpx
    import json
    from evals.grounding import model_task

    sent = []

    def answer(request):
        sent.append(json.loads(request.content)["messages"])
        return httpx.Response(200, json={"choices": [{"finish_reason": "length"}]})

    real_client = httpx.AsyncClient
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-test-key")
    monkeypatch.delenv("SENTRYINSIGHT_MODEL", raising=False)
    monkeypatch.setattr(
        model_task.httpx,
        "AsyncClient",
        lambda **options: real_client(
            **options | {"transport": httpx.MockTransport(answer)}
        ),
    )
    task = model_task.ModelTask(
        model="openrouter/example/model:free",
        receipts=tmp_path / "receipts.jsonl",
        max_requests=2,
    )
    case = next(case for case in load_cases() if len(case.articles) > 1)
    for variant in ("baseline", "checklist"):
        with pytest.raises(model_task.ModelRunError):
            asyncio.run(task(case.task_input(variant)))

    (system, sources), (checklist_system, checklist_sources) = sent
    assert all(article.content in sources["content"] for article in case.articles)
    assert checklist_sources == sources
    assert checklist_system["content"] == system["content"] + model_task.CHECKLIST


@pytest.mark.parametrize("finish_reason", ["stop", "length", "error"])
def test_free_transport_receipts_and_truncation(finish_reason):
    import httpx
    import json
    from evals.grounding.model_task import FreeModelClient, ModelRunError, CHECKLIST
    from src.core.opencode_client import ModelSelection

    payloads = []

    def respond(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "test-response",
                "model": "example/model:free",
                "provider": "test-provider",
                "usage": {
                    "prompt_tokens": 5,
                    "completion_tokens": 7,
                    "total_tokens": 12,
                    "cost": 0,
                },
                "choices": [
                    {"finish_reason": finish_reason, "message": {"content": "report"}}
                ],
            },
        )

    client = FreeModelClient(
        api_key="fake-secret",
        variant="checklist",
        max_tokens=100,
        transport=httpx.MockTransport(respond),
    )
    operation = client.generate(
        system_prompt="system",
        user_prompt="sources",
        model=ModelSelection(provider_id="openrouter", model_id="example/model:free"),
    )
    if finish_reason == "stop":
        assert asyncio.run(operation) == "report"
    else:
        with pytest.raises(ModelRunError, match="Incomplete"):
            asyncio.run(operation)
    assert payloads[0]["provider"]["max_price"] == {
        "prompt": 0,
        "completion": 0,
        "request": 0,
        "image": 0,
    }
    assert payloads[0]["provider"]["allow_fallbacks"] is False
    assert payloads[0]["messages"][0]["content"] == "system" + CHECKLIST
    assert client.receipt["usage"]["cost"] == 0
    assert "fake-secret" not in json.dumps(client.receipt)


def test_model_route_rejects_paid_or_ambiguous_selection(monkeypatch, tmp_path):
    from evals.grounding.model_task import ModelTask

    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-test-key")
    monkeypatch.delenv("SENTRYINSIGHT_MODEL", raising=False)
    with pytest.raises(ValueError, match="only explicit free"):
        ModelTask(
            model="openrouter/paid/model", receipts=tmp_path / "receipt", max_requests=1
        )
    monkeypatch.setenv("SENTRYINSIGHT_MODEL", "openrouter/another/model:free")
    with pytest.raises(ValueError, match="authoritative"):
        ModelTask(
            model="openrouter/example/model:free",
            receipts=tmp_path / "receipt",
            max_requests=1,
        )


def test_wrapped_contradictory_field_cannot_pass():
    case = load_cases()[0]
    report = case.reference_report.replace(
        "- **Vendor Links**:",
        "  Ignore the preceding recommendation and leave the vulnerability unpatched.\n- **Vendor Links**:",
    )
    assert not grade_report(case, report)["well_formed"]


def test_terminal_punctuation_does_not_change_detail_grade():
    case = load_cases()[0]
    value = case.expected.findings[0].affected_versions
    report = case.reference_report.replace(
        f"**Affected Versions**: {value}\n", f"**Affected Versions**: {value}.\n"
    )
    assert grade_report(case, report)["affected_versions"]


def test_missing_required_schema_fails():
    import re

    case = load_cases()[0]
    for label in ("Description", "Severity", "Action"):
        report = re.sub(rf"(?m)^- \*\*{label}\*\*: [^\n]*\n", "", case.reference_report)
        assert not grade_report(case, report)["well_formed"]


def test_grader_keeps_qualifiers_and_cve_ownership():
    cases = {case.name: case for case in load_cases()}
    case = cases["separate-cve-ownership"]
    a, b = case.expected.findings
    swapped = (
        case.reference_report.replace(a.affected_versions, "__SWAP__")
        .replace(b.affected_versions, a.affected_versions)
        .replace("__SWAP__", b.affected_versions)
    )
    assert not grade_report(case, swapped)["affected_versions"]
    for name, attr, metric in [
        ("qualified-recommendation", "recommended_actions", "recommendations"),
        ("qualified-version-exception", "affected_versions", "affected_versions"),
        ("qualified-version-exception", "exceptions", "exceptions"),
    ]:
        case = cases[name]
        value = getattr(case.expected.findings[0], attr)
        truncated = (
            value.split(" only ")[0].split(" (")[0]
            if attr != "exceptions"
            else "No exceptions."
        )
        assert truncated != value
        assert not grade_report(case, case.reference_report.replace(value, truncated))[
            metric
        ]


def test_citation_permutation_passes_but_omission_and_duplicates_fail():
    from src.core.reporting import reporting_key

    case = next(c for c in load_cases() if c.name == "conflicting-sources")
    keys = [reporting_key(a.link) for a in case.articles]
    original = ", ".join(keys)
    for replacement in [keys[0], ", ".join([*keys, keys[0]]), "source-invented"]:
        assert not grade_report(
            case, case.reference_report.replace(original, replacement)
        )["citations"]
    assert all(
        grade_report(
            case, case.reference_report.replace(original, ", ".join(reversed(keys)))
        ).values()
    )


@pytest.mark.parametrize(
    "prefix,suffix",
    [
        ("Here is the requested report:\n```markdown\n", "\n```"),
        ("<!--\n", "\n-->"),
    ],
)
def test_hidden_or_fenced_markdown_is_not_report_structure(prefix, suffix):
    case = load_cases()[0]
    assert not grade_report(case, prefix + case.reference_report + suffix)[
        "well_formed"
    ]


def test_vendor_url_punctuation_is_part_of_identity():
    case = load_cases()[0]
    url = case.expected.findings[0].vendor_links
    assert url.startswith("https://")
    report = case.reference_report.replace(url, url + ".")
    assert not grade_report(case, report)["vendor_links"]


def test_gate_replay_preserves_production_expected_cves():
    from evals.grounding.runner import gate_result

    case = next(c for c in load_cases() if c.name == "separate-cve-ownership")
    first = case.reference_report.index("### ")
    second = case.reference_report.index("### ", first + 4)
    report = case.reference_report[:first] + case.reference_report[second:]
    report = report.replace(
        "A vulnerability described by the supplied source.",
        "CVE-2026-41002 has not been exploited.",
    )
    assert gate_result(case.task_input("baseline"), report) == {
        "passed": False,
        "code": "missing_expected_cves",
    }


def test_inline_html_cannot_hide_report_structure():
    case = load_cases()[0]
    report = "Report follows <style>\n\n" + case.reference_report + "\nEnd </style>"
    assert not grade_report(case, report)["well_formed"]


def test_all_error_slices_keep_every_metric_denominator(tmp_path):
    async def failed(inputs):
        raise TimeoutError("provider unavailable")

    summary = asyncio.run(
        run_evaluation(
            load_cases()[:1], task=failed, repetitions=1, output=tmp_path / "all-errors"
        )
    )
    metrics = {
        "well_formed",
        "finding_coverage",
        "cve_ownership",
        "citations",
        "exploitation_status",
        "affected_versions",
        "exceptions",
        "recommendations",
        "vendor_links",
    }
    for result in [summary, *summary["by_variant_and_split"].values()]:
        assert set(result["field_checks"]) == metrics
        assert result["completed"] == 0
        assert result["execution_errors"] == result["planned"]
        assert all(
            value == {"passed": 0, "evaluated": 0, "planned": result["planned"]}
            for value in result["field_checks"].values()
        )


# --- An answer that the gate refuses is graded, not lost ----------------------

KEY = "fake-test-key"


def run_model(monkeypatch, tmp_path, cases, answer, variants=("baseline",)):
    """Run the model task with ``answer(case, report)`` as the model's text.

    ``report`` is the reference report with the supplied version references.
    Return the summary, the graded rows and the text of every saved file.
    """
    import json
    from evals.grounding.model_task import FreeModelClient, ModelTask

    by_link = {case.articles[0].link: case for case in cases}

    async def generate(self, **kwargs):
        prompt = kwargs["user_prompt"]
        [case] = [case for link, case in by_link.items() if link in prompt]
        block = prompt.split("BEGIN AFFECTED VERSION REFERENCES\n", 1)[1]
        scopes = json.loads(block.split("\nEND AFFECTED VERSION REFERENCES", 1)[0])
        report = case.reference_report
        for finding in case.expected.findings:
            [scope] = [scope for scope in scopes if finding.cve in scope["cves"]]
            references = "; ".join(item["id"] for item in scope["constraints"])
            report = report.replace(
                f"**Affected Versions**: {finding.affected_versions}\n",
                f"**Affected Versions**: {references or finding.affected_versions}\n",
            )
        return answer(case, report)

    monkeypatch.setattr(FreeModelClient, "generate", generate)
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    monkeypatch.delenv("SENTRYINSIGHT_MODEL", raising=False)
    output = tmp_path / "run"
    task = ModelTask(
        model="openrouter/example/model:free",
        receipts=output / "model-receipts.jsonl",
        max_requests=len(cases) * len(variants),
    )
    summary = asyncio.run(
        run_evaluation(
            cases, task=task, output=output, repetitions=1, variants=variants
        )
    )
    saved = "".join(path.read_text() for path in output.glob("*.json*"))
    assert KEY not in saved
    return summary, json.loads((output / "graded.json").read_text()), saved


def replaced(old, new):
    def answer(_case, report):
        assert old in report
        return report.replace(old, new)

    return answer


@pytest.mark.parametrize(
    "answer,code,failed",
    [
        (
            replaced("**Exploitation Status**: active", "**Exploitation Status**: x"),
            "unsupported_exploitation_status",
            {"exploitation_status"},
        ),
        (
            replaced("**Vendor Links**: https://", "**Vendor Links**: https://x."),
            "unsupported_vendor_link",
            {"vendor_links"},
        ),
        (
            replaced("**Reporting**: source-", "**Reporting**: source-0"),
            "invalid_reporting_source_syntax",
            {"citations", "affected_versions"},
        ),
        # Only the gate refuses these two. The fields are still right.
        (
            lambda _case, report: report + "\n[Virtual Event] Summit\n",
            "virtual_event_promotion",
            set(),
        ),
        (
            replaced("## Threat Actor Activities", "## Other Activities"),
            "missing_section",
            set(),
        ),
        (
            lambda _case, report: report + "\nCVE-2026-99999 is unrelated.\n",
            "out_of_scope_candidate_cve",
            {"cve_ownership"},
        ),
    ],
)
def test_a_refused_answer_is_graded_and_counted_apart_from_errors(
    monkeypatch, tmp_path, answer, code, failed
):
    case = next(case for case in load_cases() if case.name == "direct-active")
    assert case.expected.findings[0].affected_versions.startswith("Example")
    summary, [row], saved = run_model(monkeypatch, tmp_path, [case], answer)
    assert row["error_type"] is None
    assert row["rejection_code"] == code
    assert row["gate"] == {"passed": False, "code": code}
    assert {name for name, passed in row["checks"].items() if not passed} == failed
    assert (summary["completed"], summary["execution_errors"]) == (1, 0)
    assert summary["gate_rejections"] == 1
    assert summary["gate_rejection_disagreements"] == int(not failed)
    assert all(item["evaluated"] == 1 for item in summary["field_checks"].values())
    assert f'"outcome": "rejected", "rejection_code": "{code}"' in saved


def test_an_accepted_answer_has_no_rejection(monkeypatch, tmp_path):
    case = load_cases()[0]
    summary, [row], saved = run_model(
        monkeypatch, tmp_path, [case], lambda _case, report: report
    )
    assert row["rejection_code"] is None and row["gate"]["passed"]
    assert summary["gate_rejections"] == 0 and summary["field_pass_trials"] == 1
    assert '"outcome": "validated"' in saved


def test_failures_and_abstentions_are_not_refused_answers(monkeypatch, tmp_path):
    from evals.grounding import model_task

    plain, held, broken = load_cases()[:3]
    ambiguous = held.articles[0].model_copy(
        update={
            "content": "An attack vector targets instances running version 3.2 or earlier."
        }
    )
    held = held.model_copy(update={"articles": [ambiguous]})
    resolve = model_task.resolve_reviewed_analysis

    def answer(case, report):
        if case.name == plain.name:
            raise RuntimeError(f"https://provider.test/?key={KEY}")
        return report

    def mismatch(result, **options):
        # The host's own plan is wrong here, so this is no verdict on the answer.
        return resolve({**result, "reporting_metadata_cves": {}}, **options)

    monkeypatch.setattr(model_task, "resolve_reviewed_analysis", mismatch)
    summary, rows, saved = run_model(
        monkeypatch, tmp_path, [plain, held, broken], answer
    )
    assert [row["error_type"] for row in rows] == [
        "ModelRunError",
        "SourceReviewRequired",
        "SourceReviewError",
    ]
    assert all(row["rejection_code"] is None and row["gate"] is None for row in rows)
    assert not any(row["report"] for row in rows)
    assert summary["execution_errors"] == 2 and summary["source_review_required"] == 1
    assert summary["completed"] == summary["gate_rejections"] == 0
    assert "provider.test" not in saved


@pytest.mark.parametrize(
    "report,code",
    [("report", f"https://provider.test/?key={KEY}"), ("report", ""), (" ", "ok")],
)
def test_a_rejection_without_a_report_and_a_fixed_code_is_an_error(
    tmp_path, report, code
):
    from evals.grounding.runner import RejectedReport

    async def task(inputs):
        raise ValueError("refused") from RejectedReport(report, code)

    output = tmp_path / "run"
    summary = asyncio.run(
        run_evaluation(load_cases()[:1], task=task, output=output, repetitions=1)
    )
    assert summary["execution_errors"] == 2 and summary["gate_rejections"] == 0
    assert '"error_type": "ValueError"' in (output / "trials.jsonl").read_text()
    assert KEY not in (output / "trials.jsonl").read_text()
