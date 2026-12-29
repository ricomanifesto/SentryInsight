"""Article metadata and background links must not manufacture findings."""

import json
import time

import pytest
from test_report_validation import VALID_REPORT
from test_version_references import source

from src.core.analyze import collect_exploitation_relevant_prompt_cves
from src.core.article_prompt import format_article_summary
from src.core.exploitation_prompt import build_exploitation_prompt
from src.core.report_validation import (
    blocking_issues,
    missing_expected_cve_ids,
    validate_report_content,
)
from src.core.reporting import reporting_key
from src.core.source_review import prepare_source_review

A = "CVE-2026-1234"
B = "CVE-2026-5678"


@pytest.mark.parametrize(
    "background",
    [
        f"For background, {B} was exploited in an earlier campaign.",
        f"## Background\n\n{B} was exploited in an earlier campaign.",
        f"Related reporting: {B} was exploited in an earlier campaign.",
        f"A separate patch-only issue {B} is also mentioned.",
    ],
)
def test_background_only_metadata_does_not_force_a_standalone_finding(background):
    article = source(f"Attackers are exploiting {A}.\n\n{background}")
    article["cves"] = [A, B]
    assert collect_exploitation_relevant_prompt_cves(
        format_article_summary(article)
    ) == [A]


@pytest.mark.parametrize(
    "sentence",
    [
        f"{A} in Example Server 2.3.1 is actively exploited.",
        f"{A} (CVSS 9.8) is being exploited.",
        f"{A} in the 4.x branch is being exploited.",
    ],
)
def test_a_version_or_score_does_not_separate_a_cve_from_its_claim(sentence):
    assert collect_exploitation_relevant_prompt_cves(sentence) == [A]


@pytest.mark.parametrize(
    "text",
    [
        f"{A} affects version 2.3. Attackers are exploiting another flaw.",
        f"{A} in Example Server 2.3.1 is not exploited.",
    ],
)
def test_whole_sentences_do_not_borrow_or_lose_a_claim(text):
    assert collect_exploitation_relevant_prompt_cves(text) == []


@pytest.mark.parametrize(
    "text",
    [
        f"Attackers are exploiting {A} in Server 2.3.1, though there is no evidence that {B} is exploited.",
        f"Attackers are exploiting {A} (CVSS 9.8); {B} (CVSS 7.5) is not known to be exploited.",
    ],
)
def test_denying_another_cve_in_the_sentence_keeps_the_exploited_one(text):
    assert collect_exploitation_relevant_prompt_cves(text) == [A]


def test_many_mentions_on_one_line_stay_fast():
    text = f"{A} 9.8 " * 4_000 + "is exploited in the wild."
    started = time.process_time()
    assert collect_exploitation_relevant_prompt_cves(text) == [A]
    assert time.process_time() - started < 5


def test_an_incomplete_cve_id_never_becomes_required_coverage():
    article = source(
        f"{A} is described. CVE-2026-12 is actively exploited in the wild."
    )
    assert (
        collect_exploitation_relevant_prompt_cves(format_article_summary(article)) == []
    )
    plan = prepare_source_review([article])
    assert '"CVE-2026-12"' not in build_exploitation_prompt(plan)


def test_independent_current_evidence_is_not_lost_to_a_background_mention():
    article = source(
        f"Attackers are exploiting {A}.\n\n"
        f"For background, {B} was previously discussed.\n\n"
        f"New telemetry confirms attackers are exploiting {B}."
    )
    article["cves"] = [A, B]
    assert set(
        collect_exploitation_relevant_prompt_cves(format_article_summary(article))
    ) == {A, B}


def required_coverage(articles, *, advisory):
    plan = prepare_source_review(articles, advisory=advisory)
    assert plan.eligible_keys
    prompt = build_exploitation_prompt(plan)
    assert "BEGIN REQUIRED CVE COVERAGE\n" in prompt
    contract = json.loads(
        prompt.split("BEGIN REQUIRED CVE COVERAGE\n", 1)[1].split(
            "\nEND REQUIRED CVE COVERAGE", 1
        )[0]
    )
    return prompt, contract


@pytest.mark.parametrize("advisory", [False, True])
def test_prompt_names_required_cves_and_their_original_reporting_keys(advisory):
    article = source(f"Attackers are actively exploiting {A}.", "primary")
    prompt, contract = required_coverage([article], advisory=advisory)
    assert contract == [{"cve": A, "reporting_keys": [reporting_key(article["link"])]}]
    assert article["content"] in prompt
    assert "Coverage does not establish active exploitation" in prompt


@pytest.mark.parametrize("advisory", [False])
@pytest.mark.parametrize(
    "background",
    [
        f"For background, {B} was exploited in an earlier campaign.",
    ],
)
def test_prompt_inventory_excludes_background_but_keeps_its_evidence(
    advisory, background
):
    article = source(f"Attackers are exploiting {A}.\n\n{background}", "primary")
    article["cves"] = [A, B]
    prompt, contract = required_coverage([article], advisory=advisory)
    assert [row["cve"] for row in contract] == [A]
    assert background in prompt


@pytest.mark.parametrize("advisory", [False])
def test_negated_exploitation_does_not_manufacture_a_required_finding(advisory):
    article = source(f"There is no evidence of exploitation of {A}.", "negative")
    article["cves"] = [A]
    prompt, contract = required_coverage([article], advisory=advisory)
    assert contract == []
    assert article["content"] in prompt


@pytest.mark.parametrize("advisory", [False])
def test_extra_reporting_is_one_cve_obligation_with_both_source_keys(advisory):
    first = source(f"Attackers are exploiting {A}.", "first")
    second = source(f"New observations confirm exploitation of {A}.", "second")
    prompt, contract = required_coverage([second, first], advisory=advisory)
    assert contract == [
        {
            "cve": A,
            "reporting_keys": sorted(reporting_key(x["link"]) for x in [first, second]),
        }
    ]
    assert "additional articles belong in that finding's Reporting field" in prompt


@pytest.mark.parametrize("advisory", [False])
def test_joint_chain_lists_every_required_identity_without_forcing_separate_findings(
    advisory,
):
    article = source(f"Attackers exploit {A} and {B} together as one chain.", "chain")
    prompt, contract = required_coverage([article], advisory=advisory)
    assert contract == [
        {"cve": cve, "reporting_keys": [reporting_key(article["link"])]}
        for cve in [A, B]
    ]
    assert (
        "source-explicit chain may cover multiple listed CVEs in one finding" in prompt
    )


@pytest.mark.parametrize(
    "location", ["summary", "coverage", "attribution", "url", "description"]
)
def test_expected_cve_requires_finding_identity_not_an_incidental_mention(location):
    report = VALID_REPORT.replace(
        "### Example Vulnerability\n",
        f"### Example Vulnerability\n- **CVE IDs**: {A}\n",
    )
    if location == "summary":
        report = report.replace(
            "Recent exploitation activity", f"{B}: Recent exploitation activity"
        )
    elif location == "coverage":
        report += f"\n## Source Coverage and Review\n\nRetained source names {B}.\n"
    elif location == "attribution":
        report += f"\n## Source Attribution\n\nA source names {B}.\n"
    elif location == "url":
        report = report.replace(
            "- **Impact**:", f"- **Reporting**: https://example.test/{B}\n- **Impact**:"
        )
    else:
        report = report.replace(
            "a vulnerable service.", f"a vulnerable service; {B} is historical context."
        )
    assert missing_expected_cve_ids(report, [A, B]) == [B]


@pytest.mark.parametrize("field", ["CVE IDs", "CVE ID"])
def test_one_joint_finding_covers_each_explicit_member_of_the_chain(field):
    report = VALID_REPORT.replace(
        "### Example Vulnerability\n",
        f"### Example Vulnerability\n- **{field}**: {A}, {B}\n",
    )
    assert missing_expected_cve_ids(report, [A, B]) == []


def test_historical_cve_heading_still_supplies_finding_identity():
    report = VALID_REPORT.replace(
        "### Example Vulnerability", f"### Example Vulnerability ({A})"
    )
    assert missing_expected_cve_ids(report, [A]) == []


def test_missing_required_finding_identity_is_detected_and_advisory_under_advisory_mode():
    report = VALID_REPORT.replace(
        "Recent exploitation activity", f"{B}: Recent exploitation activity"
    )
    issues = validate_report_content(report, expected_cves=[B])
    assert [issue.code for issue in issues] == ["missing_expected_cves"]
    assert blocking_issues(issues) == []
