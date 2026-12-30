import asyncio
import json

import pytest

from evals.grounding.dataset import load_cases
from evals.grounding.regrade import regrade_saved_run
from evals.grounding.runner import RejectedReport, run_evaluation


@pytest.fixture
def saved_run(tmp_path):
    case = load_cases()[0]

    async def task(inputs):
        if inputs.variant == "checklist":
            raise TimeoutError("not retained")
        return case.reference_report

    path = tmp_path / "original"
    asyncio.run(run_evaluation([case], task=task, output=path, repetitions=1))
    return path


def mutate(path, filename, operation):
    file = path / filename
    data = json.loads(file.read_text())
    operation(data)
    file.write_text(json.dumps(data))


def test_regrade_retains_originals_and_reports_error_denominators(saved_run, tmp_path):
    before = {p.name: p.read_bytes() for p in saved_run.iterdir()}
    output = tmp_path / "v2"
    summary = regrade_saved_run(saved_run, output)
    assert before == {p.name: p.read_bytes() for p in saved_run.iterdir()}
    assert summary["planned"] == 2
    assert summary["execution_errors"] == 1
    assert summary["field_pass_trials"] == 1
    assert summary["narrative_review_required"] == 1
    assert summary["checks"]["exploitation_status"] == {
        "pass": 1,
        "fail": 0,
        "not_evaluated": 1,
        "planned": 2,
    }
    rows = json.loads((output / "graded.json").read_text())
    assert rows[0]["original"] == json.loads((saved_run / "graded.json").read_text())[0]
    assert rows[1]["grade"]["checks"]["well_formed"]["state"] == "not_evaluated"
    manifest = json.loads((output / "manifest.json").read_text())
    assert manifest["complete"] and manifest["model_calls"] == 0
    assert manifest["input_files"]["trials.jsonl"]
    assert manifest["grader_files"]["evals/grounding/grading.py"]
    with pytest.raises(FileExistsError):
        regrade_saved_run(saved_run, output)


@pytest.mark.parametrize(
    "filename,operation",
    [
        ("manifest.json", lambda d: d.update(complete=False)),
        ("manifest.json", lambda d: d.update(planned=3)),
        ("manifest.json", lambda d: d.update(dataset_sha256="changed")),
        (
            "manifest.json",
            lambda d: d["source_files"].update(
                {"evals/grounding/data/answers.json": "changed"}
            ),
        ),
        ("graded.json", lambda d: d[0].update(report="changed")),
        ("graded.json", lambda d: d[0].update(split="holdout")),
        ("graded.json", lambda d: d[0]["checks"].update(exploitation_status=False)),
        ("graded.json", lambda d: d.append(d[0])),
    ],
)
def test_inconsistent_run_is_rejected_before_output_creation(
    saved_run, tmp_path, filename, operation
):
    mutate(saved_run, filename, operation)
    with pytest.raises(ValueError):
        regrade_saved_run(saved_run, tmp_path / "v2")
    assert not (tmp_path / "v2").exists()


def test_raw_trial_identity_cannot_be_replaced(saved_run, tmp_path):
    path = saved_run / "trials.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[0]["report"] = "changed"
    path.write_text("\n".join(json.dumps(row) for row in rows))
    with pytest.raises(ValueError):
        regrade_saved_run(saved_run, tmp_path / "v2")


def test_output_cannot_modify_original_run(saved_run):
    with pytest.raises(ValueError, match="outside"):
        regrade_saved_run(saved_run, saved_run / "v2")


def test_regrade_preserves_original_split_breakdown(tmp_path):
    development = next(c for c in load_cases() if c.split == "development")
    holdout = next(c for c in load_cases() if c.split == "holdout")
    cases = [development, holdout]

    async def task(inputs):
        case = next(c for c in cases if c.name == inputs.name)
        report = case.reference_report
        if case.split == "holdout" and inputs.variant == "checklist":
            report = report.replace(
                "**Exploitation Status**: ", "**Exploitation Status**: invalid "
            )
        return report

    saved = tmp_path / "original"
    asyncio.run(run_evaluation(cases, task=task, output=saved, repetitions=1))
    summary = regrade_saved_run(saved, tmp_path / "v2")
    splits = summary["by_variant_and_split"]
    assert set(splits) == {
        "baseline/development",
        "baseline/holdout",
        "checklist/development",
        "checklist/holdout",
    }
    assert all(item["planned"] == 1 for item in splits.values())
    assert splits["baseline/holdout"]["field_pass_trials"] == 1
    assert splits["checklist/development"]["field_pass_trials"] == 1
    assert splits["checklist/holdout"]["field_pass_trials"] == 0
    assert summary["by_variant"]["checklist"]["planned"] == 2


def test_failure_during_final_verification_leaves_incomplete_receipt(
    saved_run, tmp_path, monkeypatch
):
    import evals.grounding.regrade as module

    snapshot = module.grader_snapshot()
    calls = iter([snapshot, {**snapshot, "changed": "yes"}])
    monkeypatch.setattr(module, "grader_snapshot", lambda: next(calls))
    output = tmp_path / "v2"
    with pytest.raises(RuntimeError, match="remains incomplete"):
        regrade_saved_run(saved_run, output)
    assert json.loads((output / "manifest.json").read_text())["complete"] is False


@pytest.fixture
def refused_run(tmp_path):
    case = load_cases()[0]
    status = case.expected.findings[0].status
    wrong = case.reference_report.replace(
        f"**Exploitation Status**: {status}", "**Exploitation Status**: potential"
    )
    assert wrong != case.reference_report

    async def task(inputs):
        if inputs.variant == "checklist":
            raise ValueError from RejectedReport(
                wrong, "unsupported_exploitation_status"
            )
        return case.reference_report

    path = tmp_path / "refused"
    asyncio.run(run_evaluation([case], task=task, output=path, repetitions=1))
    return path


def test_regrade_grades_a_refused_answer(refused_run, tmp_path):
    summary = regrade_saved_run(refused_run, tmp_path / "v2")
    assert summary["execution_errors"] == 0
    assert summary["gate_rejections"] == 1
    assert summary["by_variant"]["baseline"]["gate_rejections"] == 0
    assert summary["checks"]["exploitation_status"] == {
        "pass": 1,
        "fail": 1,
        "not_evaluated": 0,
        "planned": 2,
    }


@pytest.mark.parametrize(
    "operation",
    [
        lambda row: row.update(rejection_code=None),
        lambda row: row.update(gate={"passed": True, "code": None}),
        lambda row: row.update(gate={"passed": False, "code": "other"}),
    ],
)
def test_regrade_rejects_a_changed_refusal(refused_run, tmp_path, operation):
    mutate(refused_run, "graded.json", lambda rows: operation(rows[1]))
    with pytest.raises(ValueError):
        regrade_saved_run(refused_run, tmp_path / "v2")


def test_a_run_saved_without_rejection_codes_is_still_regraded(saved_run, tmp_path):
    def forget(row):
        del row["rejection_code"]

    mutate(saved_run, "graded.json", lambda rows: [forget(row) for row in rows])
    path = saved_run / "trials.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        forget(row)
    path.write_text("\n".join(json.dumps(row) for row in rows))
    summary = regrade_saved_run(saved_run, tmp_path / "v2")
    assert summary["execution_errors"] == 1 and summary["gate_rejections"] == 0
    assert summary["field_pass_trials"] == 1
