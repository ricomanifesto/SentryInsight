"""Longitudinal prior-archive prompt context, triage parity, and modular docs."""

from __future__ import annotations

import asyncio
import importlib
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from scripts.build_static_artifact import StaticArtifactError, check_public_tree
from src.core import exploitation_triage as triage
from src.core.exploitation_decisions import (
    LABELS,
    NOT_EXPLOITATION,
    RELEVANT,
    ArticleDecision,
    DecisionResult,
)
from src.core.exploitation_prompt import (
    build_exploitation_prompt,
    count_prompt_tokens,
    estimate_prompt_tokens,
)
from src.core.prior_coverage import (
    DEFAULT_MAX_REPORTS,
    collect_prior_coverage,
    resolve_prior_coverage_before_date,
    resolve_prior_coverage_reports_dir,
)
from src.core.public_site import emitted_origin
from src.core.reporting import reporting_fragment
from src.core.source_review import prepare_source_review

REPO_ROOT = Path(__file__).resolve().parents[1]
DIGEST_ARCHIVE_ROOT = f"{emitted_origin('SentryDigest')}archive/"


def _article(
    cve: str,
    *,
    slug: str,
    status_sentence: str = "is actively exploited",
    version_line: str | None = "Affected versions: Example Gateway 1.0.",
) -> dict:
    parts = [f"{cve} {status_sentence}."]
    if version_line:
        parts.append(version_line)
    parts.append("Customers should install the vendor update.")
    return {
        "title": f"Advisory for {cve}",
        "source": "Fictional Security Bulletin",
        "link": f"https://example.test/advisories/{slug}",
        "content": "\n\n".join(parts),
        "content_kind": "article",
        "source_links": [f"https://vendor.example.test/advisories/{slug}"],
    }


def _archive_report(
    report_date: str,
    findings: list[dict],
) -> str:
    """Build a valid schema-4 dated report artifact for archive fixtures."""
    blocks = [
        "---",
        "schema_version: 4",
        f"report_date: {report_date}",
        f"generated_at: {report_date}T12:00:00Z",
        f"digest_issue_url: {DIGEST_ARCHIVE_ROOT}{report_date}/",
        "---",
        "",
        "# Exploitation Report",
        "",
        "## Executive Summary",
        "",
        "Archived summary paragraph one.",
        "",
        "Archived summary paragraph two.",
        "",
        "## Active Exploitation Details",
        "",
    ]
    for finding in findings:
        reporting_links = ", ".join(
            f"[{pub} — {title}]({url})" for pub, title, url in finding["reporting"]
        )
        blocks.extend(
            [
                f"### {finding['title']}",
                f"- **Description**: {finding.get('description', 'Archived prose that must never leak.')}",
                f"- **Severity**: {finding.get('severity', 'high')}",
                f"- **Exploitation Status**: {finding['exploitation_status']}",
                f"- **Action**: {finding.get('action', 'patch')}",
                f"- **CVE IDs**: {', '.join(finding['cves'])}",
                f"- **Reporting**: {reporting_links}",
                "- **Affected Versions**: Example Gateway 1.0",
                "- **Affected Versions Status**: supported",
                "- **Exceptions**: Not stated in supplied sources.",
                "- **Recommended Actions**: Install the vendor patch.",
                "- **Vendor Links**: Not stated in supplied sources.",
                "",
            ]
        )
    blocks.extend(
        [
            "## Affected Systems and Products",
            "",
            "- **Example Gateway**: Version 1.0",
            "",
            "## Attack Vectors and Techniques",
            "",
            "- **Remote attack**: Network exploitation",
            "",
            "## Threat Actor Activities",
            "",
            "- **Unknown operator**: Observed scanning",
            "",
        ]
    )
    return "\n".join(blocks)


def _write_archive(
    reports_dir: Path,
    report_date: str,
    findings: list[dict],
    filename: str | None = None,
) -> Path:
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = reports_dir / (filename or f"{report_date}.md")
    path.write_text(_archive_report(report_date, findings), encoding="utf-8")
    return path


def _fake_triage_client(choices: list[tuple[str, float]]):
    class FakeClient:
        async def classify(self, articles):
            assert len(articles) == len(choices)
            decisions = []
            for idx, (label, prob) in enumerate(choices):
                other = (1.0 - prob) / (len(LABELS) - 1)
                probs = {k: prob if k == label else other for k in LABELS}
                decisions.append(ArticleDecision(idx, label, probs, prob))
            return DecisionResult(
                tuple(decisions),
                ("typesafe/jev-1.13",),
                100,
                0.0001,
                0,
                0.01,
            )

    return FakeClient()


def test_prompt_is_byte_identical_when_prior_coverage_is_none_or_empty(tmp_path):
    plan = prepare_source_review([_article("CVE-2026-42001", slug="one")])
    baseline = build_exploitation_prompt(plan)

    assert build_exploitation_prompt(plan, prior_coverage=None) == baseline
    assert build_exploitation_prompt(plan, prior_coverage=[]) == baseline
    assert "BEGIN PRIOR ARCHIVE CONTEXT" not in baseline

    # Archive with no matching CVEs also produces empty prior coverage and identical prompt.
    reports_dir = tmp_path / "reports"
    _write_archive(
        reports_dir,
        "2026-11-01",
        [
            {
                "title": "Unrelated router flaw",
                "cves": ["CVE-2026-99999"],
                "exploitation_status": "active",
                "reporting": [
                    ("Bulletin", "Other story", "https://example.test/other")
                ],
            }
        ],
    )
    prior = collect_prior_coverage(
        plan, reports_dir=reports_dir, before_date="2026-11-10"
    )
    assert prior == []
    assert build_exploitation_prompt(plan, prior_coverage=prior) == baseline


def test_collect_prior_coverage_is_deterministic_scoped_and_strictly_before_date(
    tmp_path,
):
    reports_dir = tmp_path / "reports"
    url_a1 = "https://example.test/story-a1"
    url_a2 = "https://example.test/story-a2"
    url_b1 = "https://example.test/story-b1"
    url_same_day = "https://example.test/story-same-day"
    url_future = "https://example.test/story-future"

    # Day 1: CVE-2026-50002 (potential) and unrelated CVE-2026-99999
    _write_archive(
        reports_dir,
        "2026-11-01",
        [
            {
                "title": "Gateway issue day 1",
                "cves": ["CVE-2026-50002"],
                "exploitation_status": "potential",
                "reporting": [("Bulletin", "Day 1", url_b1)],
            },
            {
                "title": "Unrelated issue",
                "cves": ["CVE-2026-99999"],
                "exploitation_status": "active",
                "reporting": [("Bulletin", "Unrelated", "https://example.test/u")],
            },
        ],
    )
    # Day 2: CVE-2026-50001 appears in TWO findings; first finding owns the date observation.
    _write_archive(
        reports_dir,
        "2026-11-03",
        [
            {
                "title": "Primary finding for 50001",
                "cves": ["CVE-2026-50001"],
                "exploitation_status": "observed",
                "reporting": [
                    ("Bulletin", "Second link", url_a2),
                    ("Bulletin", "First link", url_a1),
                ],
            },
            {
                "title": "Duplicate finding for 50001",
                "cves": ["CVE-2026-50001"],
                "exploitation_status": "active",
                "reporting": [("Bulletin", "Ignored dup", "https://example.test/dup")],
            },
            {
                "title": "Gateway issue day 2",
                "cves": ["CVE-2026-50002"],
                "exploitation_status": "active",
                "reporting": [("Bulletin", "Day 2", url_a1)],
            },
        ],
    )
    # Same-day report (must be excluded when before_date="2026-11-05")
    _write_archive(
        reports_dir,
        "2026-11-05",
        [
            {
                "title": "Same day finding",
                "cves": ["CVE-2026-50001"],
                "exploitation_status": "active",
                "reporting": [("Bulletin", "Same day", url_same_day)],
            }
        ],
    )
    # Future report (must be excluded when before_date="2026-11-05")
    _write_archive(
        reports_dir,
        "2026-11-06",
        [
            {
                "title": "Future finding",
                "cves": ["CVE-2026-50001"],
                "exploitation_status": "not_observed",
                "reporting": [("Bulletin", "Future", url_future)],
            }
        ],
    )

    # Include an ineligible/held source in strict mode to verify only eligible_catalog CVEs match.
    held_article = {
        "title": "Held ambiguous advisory",
        "source": "Bulletin",
        "link": "https://example.test/advisories/held",
        "content": ("CVE-2026-99999 is discussed. Versions before 2.0 are affected."),
        "content_kind": "article",
    }
    plan = prepare_source_review(
        [
            _article("CVE-2026-50002", slug="two"),
            _article("CVE-2026-50001", slug="one"),
            held_article,
        ],
        advisory=False,
    )
    assert len(plan.eligible_keys) == 2

    prior = collect_prior_coverage(
        plan, reports_dir=reports_dir, before_date="2026-11-05"
    )

    assert prior == [
        {
            "cve_id": "CVE-2026-50001",
            "report_dates_count": 1,
            "latest_report_date": "2026-11-03",
            "latest_exploitation_status": "observed",
            "previously_cited_reporting_keys": sorted(
                [reporting_fragment(url_a1), reporting_fragment(url_a2)]
            ),
        },
        {
            "cve_id": "CVE-2026-50002",
            "report_dates_count": 2,
            "latest_report_date": "2026-11-03",
            "latest_exploitation_status": "active",
            "previously_cited_reporting_keys": [reporting_fragment(url_a1)],
        },
    ]
    for entry in prior:
        assert set(entry) == {
            "cve_id",
            "report_dates_count",
            "latest_report_date",
            "latest_exploitation_status",
            "previously_cited_reporting_keys",
        }
        for key in entry["previously_cited_reporting_keys"]:
            assert re.fullmatch(r"reporting-[0-9a-f]{12}", str(key))


def test_collect_prior_coverage_bounds_scanned_reports_to_latest_window(tmp_path):
    reports_dir = tmp_path / "reports"
    cve = "CVE-2026-51001"
    for day in range(1, 36):
        month = 10 if day <= 31 else 11
        day_num = day if day <= 31 else day - 31
        date_str = f"2026-{month:02d}-{day_num:02d}"
        _write_archive(
            reports_dir,
            date_str,
            [
                {
                    "title": f"Finding on {date_str}",
                    "cves": [cve],
                    "exploitation_status": "active",
                    "reporting": [
                        ("Bulletin", f"Story {day}", f"https://example.test/s-{day}")
                    ],
                }
            ],
        )

    plan = prepare_source_review([_article(cve, slug="window")])
    prior = collect_prior_coverage(
        plan, reports_dir=reports_dir, before_date="2026-11-10"
    )

    assert len(prior) == 1
    assert prior[0]["report_dates_count"] == DEFAULT_MAX_REPORTS == 30
    assert prior[0]["latest_report_date"] == "2026-11-04"


def test_collect_prior_coverage_skips_corrupt_unparseable_and_mismatched_archives(
    tmp_path,
):
    reports_dir = tmp_path / "reports"
    cve = "CVE-2026-52001"
    valid_url = "https://example.test/valid-prior"
    valid_path = _write_archive(
        reports_dir,
        "2026-11-01",
        [
            {
                "title": "Valid prior finding",
                "cves": [cve],
                "exploitation_status": "potential",
                "reporting": [("Bulletin", "Valid", valid_url)],
            }
        ],
    )
    # Corrupt markdown (no front matter)
    (reports_dir / "2026-11-02.md").write_text("corrupt content\n", encoding="utf-8")
    # Invalid UTF-8 bytes
    (reports_dir / "2026-11-03.md").write_bytes(b"\xff\xfe\x00not utf8")
    # Invalid calendar date filename
    (reports_dir / "2026-02-31.md").write_text("bad date\n", encoding="utf-8")
    # Mismatched front-matter date trying to sneak a future report under an earlier filename
    _write_archive(
        reports_dir,
        "2026-11-15",
        [
            {
                "title": "Mismatched date finding",
                "cves": [cve],
                "exploitation_status": "active",
                "reporting": [("Bulletin", "Future", "https://example.test/future")],
            }
        ],
        filename="2026-11-04.md",
    )
    # Symlinked archive file must be ignored
    (reports_dir / "2026-11-05.md").symlink_to(valid_path)

    plan = prepare_source_review([_article(cve, slug="resilient")])
    prior = collect_prior_coverage(
        plan, reports_dir=reports_dir, before_date="2026-11-10"
    )

    assert prior == [
        {
            "cve_id": cve,
            "report_dates_count": 1,
            "latest_report_date": "2026-11-01",
            "latest_exploitation_status": "potential",
            "previously_cited_reporting_keys": [reporting_fragment(valid_url)],
        }
    ]


def test_prompt_includes_prior_archive_block_with_fail_closed_editorial_instructions(
    tmp_path,
):
    reports_dir = tmp_path / "reports"
    cve = "CVE-2026-53001"
    prior_url = "https://example.test/prior-article"
    _write_archive(
        reports_dir,
        "2026-11-02",
        [
            {
                "title": "Archived gateway issue",
                "description": "SENTINEL_PROSE_MUST_NOT_LEAK",
                "cves": [cve],
                "exploitation_status": "active",
                "reporting": [("Bulletin", "Prior", prior_url)],
            }
        ],
    )
    plan = prepare_source_review([_article(cve, slug="current")])
    prior = collect_prior_coverage(
        plan, reports_dir=reports_dir, before_date="2026-11-05"
    )
    prompt = build_exploitation_prompt(plan, prior_coverage=prior)

    assert "BEGIN PRIOR ARCHIVE CONTEXT" in prompt
    assert "END PRIOR ARCHIVE CONTEXT" in prompt
    assert json.dumps(prior, ensure_ascii=True) in prompt
    assert "SENTINEL_PROSE_MUST_NOT_LEAK" not in prompt
    assert "editorial memory only" in prompt
    assert "NOT source evidence" in prompt
    for field_name in (
        "Exploitation Status",
        "Severity",
        "Action",
        "Affected Versions",
        "Exceptions",
        "Recommended Actions",
        "Vendor Links",
        "Reporting",
    ):
        assert field_name in prompt.split("BEGIN PRIOR ARCHIVE CONTEXT", 1)[1]
    assert prompt.index("BEGIN PRIOR ARCHIVE CONTEXT") < prompt.index(
        "FINAL OUTPUT CHECKS"
    )


def test_triage_estimate_and_analyze_prompt_parity_with_prior_coverage(tmp_path):
    import src.core.analyze as analyze

    analyze = importlib.reload(analyze)
    reports_dir = tmp_path / "reports"
    cve_kept = "CVE-2026-54001"
    cve_drop = "CVE-2026-54002"
    _write_archive(
        reports_dir,
        "2026-11-01",
        [
            {
                "title": "Kept prior issue",
                "cves": [cve_kept],
                "exploitation_status": "active",
                "reporting": [("Bulletin", "Kept", "https://example.test/p-kept")],
            },
            {
                "title": "Dropped prior issue",
                "cves": [cve_drop],
                "exploitation_status": "observed",
                "reporting": [("Bulletin", "Drop", "https://example.test/p-drop")],
            },
        ],
    )
    articles = [
        _article(cve_kept, slug="kept"),
        _article(cve_drop, slug="drop"),
    ]
    cfg = {
        "output_path": str(tmp_path / "index.md"),
        "before_date": "2026-11-05",
        "analysis": {
            "triage": {"mode": "enabled", "min_probability": 0.95, "timeout_seconds": 8}
        },
    }

    outcome = asyncio.run(
        triage.triage_articles(
            articles,
            cfg,
            client_factory=lambda _s: _fake_triage_client(
                [(RELEVANT, 0.99), (NOT_EXPLOITATION, 0.99)]
            ),
        )
    )
    assert outcome is not None
    assert len(outcome.kept) == 1

    captured_full: list[str] = []
    captured_triaged: list[str] = []

    class Capture:
        def __init__(self, sink: list[str]):
            self.sink = sink

        async def generate(self, **kwargs):
            self.sink.append(kwargs["user_prompt"])
            return "# Exploitation Report\n"

    asyncio.run(
        analyze.analyze_exploitation(articles, cfg, model_client=Capture(captured_full))
    )
    asyncio.run(
        analyze.analyze_exploitation(
            outcome.kept, cfg, model_client=Capture(captured_triaged)
        )
    )

    assert "BEGIN PRIOR ARCHIVE CONTEXT" in captured_full[0]
    assert cve_drop in captured_full[0].split("BEGIN PRIOR ARCHIVE CONTEXT", 1)[1]
    assert "BEGIN PRIOR ARCHIVE CONTEXT" in captured_triaged[0]
    assert (
        cve_drop not in captured_triaged[0].split("BEGIN PRIOR ARCHIVE CONTEXT", 1)[1]
    )

    assert outcome.receipt["prompt_tokens_full"] == len(
        analyze.tokenizer.encode(captured_full[0])
    )
    assert outcome.receipt["prompt_tokens_triaged"] == len(
        analyze.tokenizer.encode(captured_triaged[0])
    )
    assert (
        estimate_prompt_tokens(
            articles,
            advisory=False,
            reports_dir=reports_dir,
            before_date="2026-11-05",
        )
        == outcome.receipt["prompt_tokens_full"]
    )


def test_configured_cutoff_keeps_same_day_and_later_reports_out_of_the_prompt(
    tmp_path,
):
    import src.core.analyze as analyze

    cve = "CVE-2026-54101"
    titles = {
        "2026-11-04": "Reported before the cutoff",
        "2026-11-05": "Reported on the cutoff date",
        "2026-11-06": "Reported after the cutoff",
    }
    for day, title in titles.items():
        _write_archive(
            tmp_path / "reports",
            day,
            [
                {
                    "title": title,
                    "cves": [cve],
                    "exploitation_status": "active",
                    "reporting": [("Bulletin", title, f"https://example.test/{day}")],
                }
            ],
        )
    prompts: list[str] = []

    class Capture:
        async def generate(self, **kwargs):
            prompts.append(kwargs["user_prompt"])
            return "# Exploitation Report\n"

    asyncio.run(
        analyze.analyze_exploitation(
            [_article(cve, slug="current")],
            {"output_path": str(tmp_path / "index.md"), "before_date": "2026-11-05"},
            model_client=Capture(),
        )
    )

    [prompt] = prompts
    prior = prompt.split("BEGIN PRIOR ARCHIVE CONTEXT", 1)[1]
    prior = prior.split("END PRIOR ARCHIVE CONTEXT", 1)[0]
    dates_in_prompt = [day for day in titles if day in prior]
    assert dates_in_prompt == ["2026-11-04"], "reports past the configured cutoff"


def test_max_input_tokens_checked_against_actual_prompt_including_prior_coverage(
    tmp_path,
):
    import src.core.analyze as analyze

    analyze = importlib.reload(analyze)
    reports_dir = tmp_path / "reports"
    cve = "CVE-2026-55001"
    _write_archive(
        reports_dir,
        "2026-11-01",
        [
            {
                "title": "Budget test prior",
                "cves": [cve],
                "exploitation_status": "active",
                "reporting": [("Bulletin", "Prior", "https://example.test/budget")],
            }
        ],
    )
    articles = [_article(cve, slug="budget")]
    plan = prepare_source_review(articles)
    base_tokens = count_prompt_tokens(build_exploitation_prompt(plan))
    prior = collect_prior_coverage(
        plan, reports_dir=reports_dir, before_date="2026-11-05"
    )
    with_prior_tokens = count_prompt_tokens(
        build_exploitation_prompt(plan, prior_coverage=prior)
    )
    assert with_prior_tokens > base_tokens

    # Budget fits base prompt, but NOT base + prior archive context.
    cfg = {
        "output_path": str(tmp_path / "index.md"),
        "before_date": "2026-11-05",
        "analysis": {"max_input_tokens": base_tokens},
    }
    client = AsyncMock()
    result = asyncio.run(
        analyze.analyze_exploitation(articles, cfg, model_client=client)
    )
    assert result["error_class"] == "input_budget_exceeded"
    client.generate.assert_not_called()


def test_workflow_aligns_triage_and_analysis_prior_coverage(tmp_path, monkeypatch):
    import src.core.analyze as analyze
    import src.core.workflow as workflow

    analyze = importlib.reload(analyze)
    workflow = importlib.reload(workflow)
    reports_dir = tmp_path / "reports"
    cve = "CVE-2026-56001"
    _write_archive(
        reports_dir,
        "2026-11-01",
        [
            {
                "title": "Workflow prior finding",
                "cves": [cve],
                "exploitation_status": "active",
                "reporting": [("Bulletin", "WF", "https://example.test/wf")],
            }
        ],
    )
    articles = [_article(cve, slug="wf")]
    monkeypatch.setattr(workflow, "filter_exploitation_articles", lambda items: items)
    monkeypatch.setattr(
        triage,
        "_default_client",
        lambda _s: _fake_triage_client([(RELEVANT, 0.99)]),
    )
    monkeypatch.setenv(triage.RECEIPT_ENV_PATH, str(tmp_path / "triage.json"))

    captured: list[str] = []

    class Capture:
        async def generate(self, **kwargs):
            captured.append(kwargs["user_prompt"])
            return "# Exploitation Report\n"

    real_analyze = workflow.analyze_exploitation

    async def analyze_with_capture(items, cfg):
        return await real_analyze(items, cfg, model_client=Capture())

    monkeypatch.setattr(workflow, "analyze_exploitation", analyze_with_capture)

    state = {
        "articles": articles,
        "filtered_articles": [],
        "analysis_results": {},
        "status": "started",
        "config": {
            "output_path": str(tmp_path / "index.md"),
            "analysis": {"triage": {"mode": "shadow"}},
        },
    }
    state = asyncio.run(workflow.filter_articles(state))
    state = asyncio.run(workflow.analyze_articles(state))

    assert captured
    assert "BEGIN PRIOR ARCHIVE CONTEXT" in captured[0]
    assert state["triage"]["prompt_tokens_full"] == len(
        analyze.tokenizer.encode(captured[0])
    )


def test_resolve_prior_coverage_config_helpers(tmp_path):
    assert resolve_prior_coverage_reports_dir({}) is None
    assert resolve_prior_coverage_reports_dir({"reports_dir": None}) is None
    assert (
        resolve_prior_coverage_reports_dir(
            {
                "output_path": str(tmp_path / "index.md"),
                "analysis": {"prior_coverage": False},
            }
        )
        is None
    )
    assert (
        resolve_prior_coverage_reports_dir({"output_path": str(tmp_path / "index.md")})
        == tmp_path / "reports"
    )
    assert (
        resolve_prior_coverage_reports_dir({"reports_dir": str(tmp_path / "custom")})
        == tmp_path / "custom"
    )
    assert (
        resolve_prior_coverage_before_date({"before_date": "2026-11-05"})
        == "2026-11-05"
    )
    with pytest.raises(ValueError):
        resolve_prior_coverage_before_date({"before_date": "not-a-date"})


def test_modular_grounding_doc_and_slim_readme_contract():
    doc_path = REPO_ROOT / "docs" / "grounding-and-triage.md"
    readme_path = REPO_ROOT / "README.md"

    assert doc_path.is_file()
    doc_text = doc_path.read_text(encoding="utf-8")
    for heading in (
        "## Source Scoping and Version Reference Grammar",
        "## Clause Classification and Foreign-CVE Guards",
        "## Source Review and Rollback Journal",
        "## Article Triage Accumulator and Paired Evaluation",
    ):
        assert heading in doc_text

    readme_text = readme_path.read_text(encoding="utf-8")
    for heading in (
        "## What the Report Answers",
        "## How It Works",
        "## Run It Locally",
        "## Validation",
        "## Publishing",
    ):
        assert heading in readme_text
    assert "(docs/grounding-and-triage.md)" in readme_text
    assert "(FAILURE_RECOVERY.md)" in readme_text
    assert "(publication/README.md)" in readme_text
    assert readme_path.stat().st_size < 16000


def test_docs_grounding_and_triage_excluded_from_public_artifact(tmp_path):
    staged = tmp_path / "staged"
    target = staged / "docs" / "grounding-and-triage.md"
    target.parent.mkdir(parents=True)
    target.write_text("# Reference\n", encoding="utf-8")
    with pytest.raises(StaticArtifactError, match=r"docs/grounding-and-triage\.md"):
        check_public_tree(staged)
