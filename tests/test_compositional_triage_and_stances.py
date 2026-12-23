"""Tests for compositional co-mention triage rescue and source-stance classification."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
import json
from pathlib import Path
import re

import pytest

from src.core import exploitation_triage as triage
from src.core import triage_accumulator as accumulator
from src.core.exploitation_decisions import (
    INSUFFICIENT,
    LABELS,
    NOT_EXPLOITATION,
    RELEVANT,
    ArticleDecision,
    DecisionResult,
)
from src.core.finding_evidence import (
    FindingSourceStance,
    STANCE_CONFLICTING_CLAIMS,
    STANCE_CORROBORATED_INDEPENDENT,
    STANCE_SINGLE_OR_ECHO_SOURCE,
    SourceStanceQuote,
    classify_finding_source_stances,
)
from src.core.observability import triage_attributes
from src.core.report_artifact import (
    Action,
    ExploitationStatus,
    Finding,
    ReportArtifact,
    ReportingReference,
    Severity,
)
from src.core.report_rendering import (
    SiteBuildError,
    _render_markdown,
    finding_stance_html,
)
from src.core.reporting import build_reporting_catalog, reporting_fragment

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = (
    ROOT
    / "evals"
    / "tasks"
    / "compositional-triage-and-conflict-stance"
    / "environment"
    / "bundle"
    / "advisory-snapshot.json"
)


def _dist(label: str, probability: float) -> dict[str, float]:
    rest = (1.0 - probability) / 2.0
    return {key: probability if key == label else rest for key in LABELS}


def _make_decision(
    index: int, label: str, probability: float = 0.99
) -> ArticleDecision:
    return ArticleDecision(index, label, _dist(label, probability), 0.9)


class _StubClient:
    def __init__(self, decisions: list[tuple[str, float]]):
        self.decisions = decisions

    async def classify(self, articles):
        return DecisionResult(
            tuple(
                _make_decision(idx, *self.decisions[idx])
                for idx in range(len(articles))
            ),
            ("typesafe/jev-1.13",),
            160,
            0.0002,
            0,
            0.01,
        )


def _run_triage(
    articles: list[dict],
    decisions: list[tuple[str, float]],
    *,
    mode: str = "enabled",
    min_probability: float = 0.95,
):
    cfg = {
        "analysis": {
            "triage": {"mode": mode, "min_probability": min_probability},
        }
    }
    return asyncio.run(
        triage.triage_articles(
            articles,
            cfg,
            client_factory=lambda _s: _StubClient(decisions),
            estimator=lambda _items: None,
        )
    )


def _article(
    idx: int,
    *,
    title: str,
    content: str,
    source: str = "Threat Wire",
    link: str | None = None,
    source_links: list[str] | None = None,
    cves: list[str] | None = None,
) -> dict:
    item: dict = {
        "title": title,
        "source": source,
        "link": link or f"https://wire-{idx}.example/articles/{idx:02d}",
        "content": content,
        "content_kind": "article",
        "source_links": source_links or [],
    }
    if cves is not None:
        item["cves"] = cves
    return item


# ---------------------------------------------------------------------------
# Compositional Co-Mention Rescue in Jev Triage
# ---------------------------------------------------------------------------


def test_compositional_cve_rescue_is_order_independent():
    drop_a = _article(
        1,
        title="Helios NetGate 6.4 Deployment Architecture and Default Ports",
        content=(
            "Default branch deployments expose the management handler referenced "
            "by cve-2026-51001 on external interface eth0."
        ),
    )
    keep_b = _article(
        2,
        title="Active Exploitation of CVE-2026-51001 on Helios NetGate",
        content="CVE-2026-51001 is actively exploited in the wild.",
    )
    noise = _article(
        3,
        title="Monthly Linux Server Security Patch Update Advisory",
        content="Routine Windows cloud system report on generic vulnerability patching.",
    )

    forward = _run_triage(
        [drop_a, keep_b, noise],
        [
            (NOT_EXPLOITATION, 0.98),
            (RELEVANT, 0.99),
            (NOT_EXPLOITATION, 0.99),
        ],
    )
    reverse = _run_triage(
        [keep_b, drop_a, noise],
        [
            (RELEVANT, 0.99),
            (NOT_EXPLOITATION, 0.98),
            (NOT_EXPLOITATION, 0.99),
        ],
    )

    assert {item["link"] for item in forward.kept} == {drop_a["link"], keep_b["link"]}
    assert {item["link"] for item in reverse.kept} == {drop_a["link"], keep_b["link"]}
    for outcome in (forward, reverse):
        assert outcome.receipt["rescued_co_mention_count"] == 1
        assert outcome.receipt["rescued_by_cve_count"] == 1
        assert outcome.receipt["rescued_by_entity_count"] == 0
        assert outcome.receipt["dispositions"][triage.CO_MENTION_RESCUED] == 1
        assert outcome.receipt["would_drop_count"] == 1
        assert outcome.summary["rescued_co_mention_count"] == 1


def test_compositional_entity_anchor_rescue_is_order_independent():
    drop_a = _article(
        1,
        title="Meridian EdgeProxy Cluster Configuration Guide",
        content=(
            "Meridian EdgeProxy appliances enable reverse-tunnel session caching "
            "across regional branch nodes by default."
        ),
    )
    keep_b = _article(
        2,
        title="Active Exploitation Targets Meridian EdgeProxy Nodes",
        content="CVE-2026-51002 is actively exploited in the wild on Meridian EdgeProxy.",
    )

    forward = _run_triage(
        [drop_a, keep_b],
        [(NOT_EXPLOITATION, 0.97), (RELEVANT, 0.99)],
    )
    reverse = _run_triage(
        [keep_b, drop_a],
        [(RELEVANT, 0.99), (NOT_EXPLOITATION, 0.97)],
    )

    assert len(forward.kept) == 2
    assert len(reverse.kept) == 2
    for outcome in (forward, reverse):
        assert outcome.receipt["rescued_co_mention_count"] == 1
        assert outcome.receipt["rescued_by_cve_count"] == 0
        assert outcome.receipt["rescued_by_entity_count"] == 1
        assert outcome.receipt["would_drop_count"] == 0


def test_uncertain_and_insufficient_seeds_trigger_co_mention_rescue():
    sibling = _article(
        1,
        title="Fortinet FortiGate Default SSL Interface Topology",
        content="Fortinet FortiGate appliances bind SSL interfaces to WAN ports.",
    )
    uncertain_seed = _article(
        2,
        title="Unconfirmed Telemetry on Fortinet FortiGate Probes",
        content="Investigating potential probes against Fortinet FortiGate gateways.",
    )
    outcome_uncertain = _run_triage(
        [sibling, uncertain_seed],
        [(NOT_EXPLOITATION, 0.98), (NOT_EXPLOITATION, 0.70)],
    )
    assert outcome_uncertain.receipt["rescued_by_entity_count"] == 1
    assert len(outcome_uncertain.kept) == 2

    outcome_insufficient = _run_triage(
        [sibling, uncertain_seed],
        [(NOT_EXPLOITATION, 0.98), (INSUFFICIENT, 0.99)],
    )
    assert outcome_insufficient.receipt["rescued_by_entity_count"] == 1
    assert len(outcome_insufficient.kept) == 2


def test_noise_only_batch_rescues_zero_articles():
    noise_1 = _article(
        1,
        title="Meridian EdgeProxy Release Notes for CVE-2026-51002",
        content="Meridian EdgeProxy documentation for CVE-2026-51002.",
    )
    noise_2 = _article(
        2,
        title="Meridian EdgeProxy Configuration Overview for CVE-2026-51002",
        content="Meridian EdgeProxy deployment guide referencing CVE-2026-51002.",
    )
    outcome = _run_triage(
        [noise_1, noise_2],
        [(NOT_EXPLOITATION, 0.99), (NOT_EXPLOITATION, 0.98)],
    )
    assert outcome.kept == []
    assert outcome.receipt["rescued_co_mention_count"] == 0
    assert outcome.receipt["rescued_by_cve_count"] == 0
    assert outcome.receipt["rescued_by_entity_count"] == 0
    assert outcome.receipt["would_drop_count"] == 2


def test_generic_stopwords_never_trigger_entity_rescue():
    kept = _article(
        1,
        title="Critical Linux Windows Cloud Server Security Vulnerability Advisory",
        content=(
            "CVE-2026-51010 is actively exploited in Linux Windows Cloud Server "
            "System Patch Update Attack Exploit Report."
        ),
    )
    generic_noise = _article(
        2,
        title="Linux Windows Cloud Server Security Vulnerability Patch Update Report",
        content=(
            "System Security Advisory covering Cloud Server Attack Exploit "
            "Patch Update guidance for administrators."
        ),
    )
    cves, anchors = triage.extract_comention_anchors(generic_noise)
    assert cves == frozenset()
    assert anchors == frozenset()

    outcome = _run_triage(
        [kept, generic_noise],
        [(RELEVANT, 0.99), (NOT_EXPLOITATION, 0.99)],
    )
    assert outcome.kept == [kept]
    assert outcome.receipt["rescued_co_mention_count"] == 0


def test_anchor_batch_frequency_cap_blocks_ubiquitous_phrases():
    kept = _article(
        1,
        title="Active Exploitation Observed in Apex Horizon Deployment",
        content="CVE-2026-51020 is actively exploited in Apex Horizon environments.",
    )
    # 4 extra drop articles => total batch frequency = 5 (> 4 cap) => 0 rescued.
    drops_over_cap = [
        _article(
            idx,
            title=f"Apex Horizon Quarterly Update {idx}",
            content=f"Apex Horizon published general office news item {idx}.",
        )
        for idx in range(2, 6)
    ]
    over = _run_triage(
        [kept, *drops_over_cap],
        [(RELEVANT, 0.99)] + [(NOT_EXPLOITATION, 0.99)] * 4,
    )
    assert over.kept == [kept]
    assert over.receipt["rescued_co_mention_count"] == 0

    # 3 extra drop articles => total batch frequency = 4 (<= 4 cap) => rescued.
    at_cap = _run_triage(
        [kept, *drops_over_cap[:3]],
        [(RELEVANT, 0.99)] + [(NOT_EXPLOITATION, 0.99)] * 3,
    )
    assert at_cap.receipt["rescued_by_entity_count"] == 3
    assert len(at_cap.kept) == 4


def test_disjoint_cve_articles_are_not_conflated_by_entity_anchor():
    kept = _article(
        1,
        title="Meridian EdgeProxy Active Exploitation of CVE-2026-51002",
        content="CVE-2026-51002 is actively exploited in the wild on Meridian EdgeProxy.",
    )
    unrelated_cve = _article(
        2,
        title="Meridian EdgeProxy Fixes Minor UI Bug CVE-2026-59003",
        content="Meridian EdgeProxy resolves low-severity CVE-2026-59003 in local logs.",
    )
    outcome = _run_triage(
        [kept, unrelated_cve],
        [(RELEVANT, 0.99), (NOT_EXPLOITATION, 0.98)],
    )
    assert outcome.kept == [kept]
    assert outcome.receipt["rescued_co_mention_count"] == 0


def test_rescue_receipt_stays_content_free_and_validates_strictly(
    tmp_path, monkeypatch, caplog
):
    drop_a = _article(
        1,
        title="SENTINEL_SIBLING_TITLE Meridian EdgeProxy Topology",
        content="SENTINEL_SIBLING_BODY Meridian EdgeProxy cluster configuration.",
    )
    keep_b = _article(
        2,
        title="SENTINEL_KEEP_TITLE Meridian EdgeProxy Exploitation",
        content="SENTINEL_KEEP_BODY CVE-2026-51002 is actively exploited on Meridian EdgeProxy.",
    )
    monkeypatch.setenv(triage.RECEIPT_ENV_PATH, str(tmp_path / "triage.json"))
    caplog.set_level("INFO")
    outcome = _run_triage(
        [drop_a, keep_b],
        [(NOT_EXPLOITATION, 0.98), (RELEVANT, 0.99)],
        mode="shadow",
    )
    triage.record_outcome(outcome)
    serialized = (tmp_path / "triage.json").read_text(encoding="utf-8") + caplog.text
    for secret in (
        "SENTINEL_SIBLING_TITLE",
        "SENTINEL_SIBLING_BODY",
        "SENTINEL_KEEP_TITLE",
        "SENTINEL_KEEP_BODY",
        "Meridian EdgeProxy",
        "meridian edgeproxy",
        "CVE-2026-51002",
        "wire-1.example",
    ):
        assert secret not in serialized

    assert outcome.receipt["rescued_co_mention_count"] == 1
    assert outcome.receipt["would_drop_count"] == 0
    assert outcome.kept == [drop_a, keep_b]

    # Tampering rescue counts must fail receipt validation.
    bad_sum = json.loads(json.dumps(outcome.receipt))
    bad_sum["rescued_by_cve_count"] = 1
    with pytest.raises(triage.TriageReceiptError):
        triage.validate_receipt(bad_sum)

    bad_partial = json.loads(json.dumps(outcome.receipt))
    bad_partial.pop("rescued_by_entity_count")
    with pytest.raises(triage.TriageReceiptError):
        triage.validate_receipt(bad_partial)


# ---------------------------------------------------------------------------
# Corroboration vs. Echo vs. Conflicting Source-Stance Classifier
# ---------------------------------------------------------------------------


def test_four_blog_echo_cluster_classifies_as_single_or_echo_source():
    cve = "CVE-2026-52001"
    blogs = [
        _article(
            1,
            source="CyberWire Daily",
            link="https://cyberwire-daily.example/posts/pv-52001",
            title="PulseVault 52001 Exploited",
            content=f"{cve} is actively exploited in the wild.",
            source_links=["https://primary-advisory.example/bulletins/pv-2026-52001"],
        ),
        _article(
            2,
            source="InfoSec Brief",
            link="https://infosec-brief.example/news/pv-52001",
            title="PulseVault 52001 Attack",
            content=f"{cve} is actively exploited in the wild.",
            source_links=[
                "HTTPS://PRIMARY-ADVISORY.EXAMPLE:443/bulletins/pv-2026-52001#overview"
            ],
        ),
        _article(
            3,
            source="PatchWatch News",
            link="https://patchwatch-news.example/2026/pv-52001",
            title="PulseVault Patch Alert",
            content=f"{cve} is actively exploited in the wild.",
            source_links=[
                "https://primary-advisory.example/2026/../bulletins/pv-2026-52001"
            ],
        ),
        _article(
            4,
            source="SecOps Journal",
            link="https://secops-journal.example/articles/pv-52001",
            title="PulseVault Advisory Summary",
            content=f"{cve} is actively exploited in the wild.",
            source_links=[
                "https://primary-advisory.example/bulletins/pv-2026-52001#timeline"
            ],
        ),
    ]
    catalog = build_reporting_catalog(blogs)
    stance = classify_finding_source_stances(list(catalog.values()), [cve])
    assert stance.classification == STANCE_SINGLE_OR_ECHO_SOURCE
    assert stance.independent_source_count == 1
    assert len(stance.distinct_publisher_hosts) == 4
    assert stance.shared_upstream_urls == (
        "https://primary-advisory.example/bulletins/pv-2026-52001",
    )


def test_direct_echo_and_same_host_classify_as_single_or_echo_source():
    cve = "CVE-2026-52009"
    primary_url = "https://vendor-psirt.example/advisories/52009"
    primary = _article(
        1,
        source="Vendor PSIRT",
        link=primary_url,
        title="Primary Advisory",
        content=f"{cve} is actively exploited in the wild.",
    )
    echo_blog = _article(
        2,
        source="Daily Blog",
        link="https://daily-blog.example/posts/52009",
        title="Blog Recap",
        content=f"{cve} is actively exploited in the wild per {primary_url}.",
    )
    stance_echo = classify_finding_source_stances([primary, echo_blog], [cve])
    assert stance_echo.classification == STANCE_SINGLE_OR_ECHO_SOURCE
    assert stance_echo.independent_source_count == 1
    assert stance_echo.shared_upstream_urls == (primary_url,)

    same_host_second = _article(
        3,
        source="Vendor Blog",
        link="https://www.vendor-psirt.example/blog/52009-update",
        title="Follow-up Post",
        content=f"{cve} is actively exploited in the wild.",
    )
    stance_same_host = classify_finding_source_stances(
        [primary, same_host_second], [cve]
    )
    assert stance_same_host.classification == STANCE_SINGLE_OR_ECHO_SOURCE
    assert stance_same_host.independent_source_count == 1


def test_two_mdr_corroboration_classifies_as_corroborated_independent():
    cve = "CVE-2026-53001"
    mdr_a = _article(
        1,
        source="Northwind MDR",
        link="https://northwind-mdr.example/telemetry/cve-2026-53001",
        title="Northwind Telemetry",
        content=f"Northwind MDR telemetry confirms {cve} is actively exploited in the wild.",
        source_links=["https://northwind-mdr.example/iocs/53001"],
    )
    mdr_b = _article(
        2,
        source="Redwood Incident Response",
        link="https://redwood-ir.example/research/cve-2026-53001",
        title="Redwood IR Telemetry",
        content=f"Redwood Incident Response observed active exploitation of {cve} in attacks.",
        source_links=["https://redwood-ir.example/rules/53001"],
    )
    catalog = build_reporting_catalog([mdr_a, mdr_b])
    stance = classify_finding_source_stances(list(catalog.values()), [cve])
    assert stance.classification == STANCE_CORROBORATED_INDEPENDENT
    assert stance.independent_source_count == 2
    assert stance.distinct_publisher_hosts == (
        "northwind-mdr.example",
        "redwood-ir.example",
    )
    assert stance.shared_upstream_urls == ()
    assert len(stance.affirmative_claims) == 2
    assert stance.contradicting_claims == ()


def test_conflicting_vendor_denial_and_telemetry_preserve_quotes_and_fragments():
    cve = "CVE-2026-54001"
    cobalt_url = "https://cobalt-telemetry.example/alerts/cve-2026-54001"
    vendor_url = "https://beaconsync-vendor.example/psirt/advisory-54001"
    cobalt_quote = f"{cve} is actively exploited in the wild against internet-facing BeaconSync nodes."
    vendor_quote = f"BeaconSync PSIRT states {cve} exploitation has not been observed in customer environments."
    src_aff = _article(
        1,
        source="Cobalt Telemetry Labs",
        link=cobalt_url,
        title="Cobalt Telemetry Alert",
        content=cobalt_quote,
    )
    src_den = _article(
        2,
        source="BeaconSync PSIRT",
        link=vendor_url,
        title="BeaconSync Bulletin",
        content=vendor_quote,
    )

    forward = classify_finding_source_stances([src_aff, src_den], [cve])
    reverse = classify_finding_source_stances([src_den, src_aff], [cve])
    assert forward == reverse
    assert forward.classification == STANCE_CONFLICTING_CLAIMS
    assert len(forward.affirmative_claims) == 1
    assert len(forward.contradicting_claims) == 1
    aff = forward.affirmative_claims[0]
    con = forward.contradicting_claims[0]
    assert aff.quote == cobalt_quote
    assert aff.reporting_fragment == f"#{reporting_fragment(cobalt_url)}"
    assert re.fullmatch(r"#reporting-[0-9a-f]{12}", aff.reporting_fragment)
    assert con.quote == vendor_quote
    assert con.reporting_fragment == f"#{reporting_fragment(vendor_url)}"
    assert re.fullmatch(r"#reporting-[0-9a-f]{12}", con.reporting_fragment)
    assert con.stance == "not_observed"


def test_conflicting_unconfirmed_stance_is_detected():
    cve = "CVE-2026-54002"
    src_aff = _article(
        1,
        source="Sensor Grid",
        link="https://sensor-grid.example/alerts/54002",
        title="Sensor Grid Alert",
        content=f"{cve} is actively exploited in the wild.",
    )
    src_unconf = _article(
        2,
        source="National CERT",
        link="https://cert-national.example/advisories/54002",
        title="CERT Update",
        content=f"Exploitation of {cve} remains unconfirmed.",
    )
    stance = classify_finding_source_stances([src_aff, src_unconf], [cve])
    assert stance.classification == STANCE_CONFLICTING_CLAIMS
    assert stance.contradicting_claims[0].stance == "unconfirmed"
    assert stance.contradicting_claims[0].quote == (
        f"Exploitation of {cve} remains unconfirmed."
    )


# ---------------------------------------------------------------------------
# Additive Report Rendering & Byte-Parity Safety
# ---------------------------------------------------------------------------


def _sample_artifact() -> ReportArtifact:
    finding = Finding(
        title="BeaconSync Authentication Bypass",
        slug="beaconsync-authentication-bypass",
        severity=Severity.HIGH,
        exploitation_status=ExploitationStatus.UNKNOWN,
        action=Action.INVESTIGATE,
        cve_ids=("CVE-2026-54001",),
        reporting=(
            ReportingReference(
                publisher="Cobalt Telemetry Labs",
                title="Cobalt Alert",
                url="https://cobalt-telemetry.example/alerts/cve-2026-54001",
                digest_fragment=reporting_fragment(
                    "https://cobalt-telemetry.example/alerts/cve-2026-54001"
                ),
            ),
            ReportingReference(
                publisher="BeaconSync PSIRT",
                title="BeaconSync Bulletin",
                url="https://beaconsync-vendor.example/psirt/advisory-54001",
                digest_fragment=reporting_fragment(
                    "https://beaconsync-vendor.example/psirt/advisory-54001"
                ),
            ),
        ),
        affected_versions="BeaconSync 3.1",
        exceptions="Not stated in supplied sources.",
        recommended_actions="Review gateway logs.",
        vendor_links=(),
    )
    body = (
        "# Exploitation Report\n\n"
        "## Executive Summary\n\n"
        "Conflicting reporting surrounds BeaconSync CVE-2026-54001.\n\n"
        "## Active Exploitation Details\n\n"
        "### BeaconSync Authentication Bypass\n"
        "- **Description**: Authentication bypass in BeaconSync.\n"
        "- **Status**: Conflicting reports exist on active exploitation.\n"
    )
    return ReportArtifact(
        schema_version=5,
        report_date=date(2026, 12, 18),
        generated_at=datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc),
        digest_issue_url="https://digest.ricomanifesto.com/archive/2026-12-18/",
        body=body,
        source=body,
        findings=(finding,),
    )


def test_report_rendering_is_byte_identical_when_stances_omitted_and_renders_conflicts():
    artifact = _sample_artifact()
    base_html, base_headings, base_about = _render_markdown(artifact)
    none_html, none_headings, none_about = _render_markdown(
        artifact, finding_stances=None
    )
    assert base_html == none_html
    assert base_headings == none_headings
    assert base_about == none_about
    assert "finding-source-stance" not in base_html

    cobalt_url = "https://cobalt-telemetry.example/alerts/cve-2026-54001"
    vendor_url = "https://beaconsync-vendor.example/psirt/advisory-54001"
    stance = classify_finding_source_stances(
        [
            _article(
                1,
                source="Cobalt Telemetry Labs",
                link=cobalt_url,
                title="Cobalt Alert",
                content="CVE-2026-54001 is actively exploited in the wild against <script>alert(1)</script> nodes.",
            ),
            _article(
                2,
                source="BeaconSync PSIRT",
                link=vendor_url,
                title="BeaconSync Bulletin",
                content="BeaconSync PSIRT states CVE-2026-54001 exploitation has not been observed.",
            ),
        ],
        ["CVE-2026-54001"],
    )
    rendered_html, _, _ = _render_markdown(
        artifact,
        finding_stances={"beaconsync-authentication-bypass": stance},
    )
    assert 'data-stance="conflicting_claims"' in rendered_html
    assert f"#{reporting_fragment(cobalt_url)}" in rendered_html
    assert f"#{reporting_fragment(vendor_url)}" in rendered_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered_html
    assert "<script>" not in rendered_html

    # Also exercise corroborated_independent and single_or_echo_source branches.
    corroborated = classify_finding_source_stances(
        [
            _article(
                1,
                source="Northwind MDR",
                link="https://northwind-mdr.example/a",
                title="A",
                content=(
                    "Northwind MDR telemetry confirms CVE-2026-53001 is actively "
                    "exploited in the wild against branch gateways."
                ),
            ),
            _article(
                2,
                source="Redwood IR",
                link="https://redwood-ir.example/b",
                title="B",
                content=(
                    "Redwood IR sensors observed active exploitation of "
                    "CVE-2026-53001 across customer appliances."
                ),
            ),
        ],
        ["CVE-2026-53001"],
    )
    corr_html = finding_stance_html(corroborated)
    assert 'data-stance="corroborated_independent"' in corr_html

    echo = classify_finding_source_stances(
        [
            _article(
                1,
                source="Blog A",
                link="https://blog-a.example/1",
                title="A",
                content="CVE-2026-52001 is actively exploited in the wild.",
                source_links=["https://primary.example/adv"],
            ),
            _article(
                2,
                source="Blog B",
                link="https://blog-b.example/2",
                title="B",
                content="CVE-2026-52001 is actively exploited in the wild.",
                source_links=["https://primary.example/adv"],
            ),
        ],
        ["CVE-2026-52001"],
    )
    echo_html = finding_stance_html(echo)
    assert 'data-stance="single_or_echo_source"' in echo_html
    assert "shared upstream advisory" in echo_html


# ---------------------------------------------------------------------------
# End-to-End Parity Against the 40-Item Offline Evaluation Snapshot
# ---------------------------------------------------------------------------


def test_production_modules_match_offline_eval_snapshot():
    snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    raw_articles = snapshot["articles"]
    assert 36 <= len(raw_articles) <= 45

    articles = [
        {
            "id": item["id"],
            "title": item["title"],
            "source": item["publisher"],
            "link": item["link"],
            "content": item["content"],
            "content_kind": "article",
            "source_links": item["source_links"],
        }
        for item in raw_articles
    ]
    decisions = [
        (item["initial_decision"]["label"], item["initial_decision"]["probability"])
        for item in raw_articles
    ]

    outcome = _run_triage(
        articles,
        decisions,
        mode="enabled",
        min_probability=snapshot["min_probability"],
    )
    assert outcome.receipt["article_count"] == 40
    assert outcome.receipt["kept_count"] == 12
    assert outcome.receipt["would_drop_count"] == 28
    assert outcome.receipt["rescued_co_mention_count"] == 2
    assert outcome.receipt["rescued_by_cve_count"] == 1
    assert outcome.receipt["rescued_by_entity_count"] == 1
    assert [item["id"] for item in outcome.kept] == [
        f"art-{index:02d}" for index in range(1, 13)
    ]

    # Verify reversed input order rescues the exact same set of articles.
    rev_outcome = _run_triage(
        list(reversed(articles)),
        list(reversed(decisions)),
        mode="enabled",
        min_probability=snapshot["min_probability"],
    )
    assert {item["id"] for item in rev_outcome.kept} == {
        item["id"] for item in outcome.kept
    }
    assert rev_outcome.receipt["rescued_co_mention_count"] == 2
    assert rev_outcome.receipt["rescued_by_cve_count"] == 1
    assert rev_outcome.receipt["rescued_by_entity_count"] == 1

    # Verify source-stance classifications on the kept snapshot cohorts.
    by_id = {item["id"]: item for item in articles}
    echo_stance = classify_finding_source_stances(
        [by_id["art-05"], by_id["art-06"], by_id["art-07"], by_id["art-08"]],
        ["CVE-2026-52001"],
    )
    assert echo_stance.classification == STANCE_SINGLE_OR_ECHO_SOURCE
    assert echo_stance.independent_source_count == 1
    assert echo_stance.shared_upstream_urls == (
        "https://primary-advisory.example/bulletins/pv-2026-52001",
    )

    mdr_stance = classify_finding_source_stances(
        [by_id["art-09"], by_id["art-10"]],
        ["CVE-2026-53001"],
    )
    assert mdr_stance.classification == STANCE_CORROBORATED_INDEPENDENT
    assert mdr_stance.independent_source_count == 2
    assert mdr_stance.shared_upstream_urls == ()

    conflict_stance = classify_finding_source_stances(
        [by_id["art-11"], by_id["art-12"]],
        ["CVE-2026-54001"],
    )
    assert conflict_stance.classification == STANCE_CONFLICTING_CLAIMS
    assert len(conflict_stance.affirmative_claims) == 1
    assert len(conflict_stance.contradicting_claims) == 1
    assert (
        conflict_stance.affirmative_claims[0].reporting_fragment
        == f"#{reporting_fragment(by_id['art-11']['link'])}"
    )
    assert (
        conflict_stance.contradicting_claims[0].reporting_fragment
        == f"#{reporting_fragment(by_id['art-12']['link'])}"
    )


# ---------------------------------------------------------------------------
# Regression Tests: Legacy Receipts, URI Safety, Stance Precision & Echo Hardening
# ---------------------------------------------------------------------------


def test_legacy_five_key_prepatch_receipt_validates_and_folds():
    """Literal 5-key pre-rescue receipt must validate and fold unchanged."""
    legacy_receipt = {
        "schema_version": 1,
        "policy_version": "keep-uncertain-v2",
        "mode": "enabled",
        "status": "decided",
        "reason": None,
        "counterfactual": False,
        "requested_model": "typesafe/jev-1.13",
        "models": ["typesafe/jev-1.13"],
        "min_probability": 0.95,
        "timeout_seconds": 8.0,
        "article_count": 2,
        "kept_count": 1,
        "would_drop_count": 1,
        "dispositions": {
            "accepted_relevant": 1,
            "accepted_irrelevant": 1,
            "uncertain_kept": 0,
            "insufficient_evidence_kept": 0,
            "legacy_full": 0,
        },
        "input_tokens": 120,
        "cost": 0.0001,
        "usage_missing": 0,
        "elapsed_ms": 14,
        "prompt_tokens_full": 400,
        "prompt_tokens_triaged": 210,
        "records": [
            {
                "position": 0,
                "url_sha256": "a" * 64,
                "label": "exploitation_relevant",
                "probabilities": {
                    "exploitation_relevant": 0.98,
                    "not_exploitation": 0.01,
                    "insufficient_evidence": 0.01,
                },
                "confidence": 0.92,
                "disposition": "accepted_relevant",
            },
            {
                "position": 1,
                "url_sha256": "b" * 64,
                "label": "not_exploitation",
                "probabilities": {
                    "exploitation_relevant": 0.01,
                    "not_exploitation": 0.98,
                    "insufficient_evidence": 0.01,
                },
                "confidence": 0.91,
                "disposition": "accepted_irrelevant",
            },
        ],
    }

    assert triage.validate_receipt(legacy_receipt) is legacy_receipt
    ledger = accumulator.fold_receipts([legacy_receipt])
    assert ledger["runs_decided"] == 1
    assert ledger["unique_decided"] == 2
    assert ledger["would_drop"] == 1

    # Legacy 5-key receipt cannot carry a co_mention_rescued record.
    forged_legacy = json.loads(json.dumps(legacy_receipt))
    forged_legacy["records"][1]["disposition"] = "co_mention_rescued"
    forged_legacy["would_drop_count"] = 0
    forged_legacy["kept_count"] = 2
    forged_legacy["dispositions"]["accepted_irrelevant"] = 0
    with pytest.raises(triage.TriageReceiptError):
        triage.validate_receipt(forged_legacy)
    with pytest.raises(accumulator.TriageAccumulatorError):
        accumulator.fold_receipts([forged_legacy])

    # Receipts carrying rescue keys must include co_mention_rescued in dispositions.
    missing_disp = json.loads(json.dumps(legacy_receipt))
    missing_disp["rescued_co_mention_count"] = 0
    missing_disp["rescued_by_cve_count"] = 0
    missing_disp["rescued_by_entity_count"] = 0
    with pytest.raises(triage.TriageReceiptError):
        triage.validate_receipt(missing_disp)

    # Observability projects content-free rescue counts when present only.
    legacy_summary = {k: v for k, v in legacy_receipt.items() if k != "records"}
    assert "triage.rescued_co_mention_count" not in triage_attributes(legacy_summary)
    new_summary = {
        **legacy_summary,
        "rescued_co_mention_count": 2,
        "rescued_by_cve_count": 1,
        "rescued_by_entity_count": 1,
        "dispositions": {**legacy_receipt["dispositions"], "co_mention_rescued": 2},
    }
    attrs = triage_attributes(new_summary)
    assert attrs["triage.rescued_co_mention_count"] == 2
    assert attrs["triage.rescued_by_cve_count"] == 1
    assert attrs["triage.rescued_by_entity_count"] == 1
    assert attrs["triage.co_mention_rescued"] == 2


@pytest.mark.parametrize(
    "bad_fragment",
    [
        "javascript:alert(1)",
        "java\tscript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        "https://evil.example/phish",
        "#a#reporting-0123456789ab",
        "#reporting-0123456789ab#extra",
        "#reporting-short",
        "#reporting-ABCDEF012345",
    ],
)
def test_finding_stance_html_rejects_malicious_reporting_fragments(bad_fragment):
    stance = FindingSourceStance(
        classification=STANCE_CONFLICTING_CLAIMS,
        distinct_publisher_hosts=("a.example", "b.example"),
        independent_source_count=2,
        shared_upstream_urls=(),
        affirmative_claims=(
            SourceStanceQuote(
                source_key="source-0123456789ab",
                reporting_fragment=bad_fragment,
                publisher="Telemetry A",
                host="a.example",
                stance="affirmative",
                quote="CVE-2026-54001 is actively exploited in the wild.",
            ),
        ),
        contradicting_claims=(
            SourceStanceQuote(
                source_key="source-fedcba987654",
                reporting_fragment="#reporting-fedcba987654",
                publisher="Vendor B",
                host="b.example",
                stance="not_observed",
                quote="No exploitation observed.",
            ),
        ),
    )
    with pytest.raises(SiteBuildError):
        finding_stance_html(stance, digest_issue_url=None)
    with pytest.raises(SiteBuildError):
        finding_stance_html(
            stance, digest_issue_url="https://digest.example/2026-12-18/"
        )


@pytest.mark.parametrize(
    "bad_url",
    [
        "javascript:alert(1)",
        "java\tscript:alert(1)",
        "data:text/html,hi",
        "ftp://digest.example/2026-12-18/",
        "https://user:pass@digest.example/2026-12-18/",
        "",
        "   ",
    ],
)
def test_finding_stance_html_rejects_invalid_digest_issue_url(bad_url):
    stance = FindingSourceStance(
        classification=STANCE_CONFLICTING_CLAIMS,
        distinct_publisher_hosts=("a.example", "b.example"),
        independent_source_count=2,
        shared_upstream_urls=(),
        affirmative_claims=(
            SourceStanceQuote(
                source_key="source-0123456789ab",
                reporting_fragment="#reporting-0123456789ab",
                publisher="Telemetry A",
                host="a.example",
                stance="affirmative",
                quote="CVE-2026-54001 is actively exploited in the wild.",
            ),
        ),
        contradicting_claims=(
            SourceStanceQuote(
                source_key="source-fedcba987654",
                reporting_fragment="#reporting-fedcba987654",
                publisher="Vendor B",
                host="b.example",
                stance="not_observed",
                quote="No exploitation observed.",
            ),
        ),
    )
    with pytest.raises(SiteBuildError):
        finding_stance_html(stance, digest_issue_url=bad_url)


@pytest.mark.parametrize("bad_count", [True, False, -1])
def test_finding_stance_html_rejects_bool_or_negative_source_count(bad_count):
    stance = FindingSourceStance(
        classification=STANCE_CORROBORATED_INDEPENDENT,
        distinct_publisher_hosts=("a.example", "b.example"),
        independent_source_count=bad_count,
        shared_upstream_urls=(),
    )
    with pytest.raises(SiteBuildError):
        finding_stance_html(stance)


def test_finding_stance_html_strips_digest_url_fragment_to_avoid_double_hash():
    stance = FindingSourceStance(
        classification=STANCE_CONFLICTING_CLAIMS,
        distinct_publisher_hosts=("a.example", "b.example"),
        independent_source_count=2,
        shared_upstream_urls=(),
        affirmative_claims=(
            SourceStanceQuote(
                source_key="source-0123456789ab",
                reporting_fragment="#reporting-0123456789ab",
                publisher="Telemetry A",
                host="a.example",
                stance="affirmative",
                quote="CVE-2026-54001 is actively exploited in the wild.",
            ),
        ),
        contradicting_claims=(
            SourceStanceQuote(
                source_key="source-fedcba987654",
                reporting_fragment="#reporting-fedcba987654",
                publisher="Vendor B",
                host="b.example",
                stance="not_observed",
                quote="No exploitation observed.",
            ),
        ),
    )
    rendered = finding_stance_html(
        stance, digest_issue_url="https://digest.example/2026-12-18/#stale"
    )
    assert (
        'href="https://digest.example/2026-12-18/#reporting-0123456789ab"' in rendered
    )
    assert "#stale" not in rendered


def test_stance_classifier_avoids_false_conflicts_on_actor_double_neg_and_mitigation():
    cve = "CVE-2026-54001"
    # 1) "unknown threat actor" is actor attribution, not unconfirmed exploitation.
    src_unknown_actor = _article(
        1,
        source="Northwind MDR",
        link="https://northwind-mdr.example/alerts/54001",
        title="Northwind Alert",
        content=(
            f"{cve} is actively exploited in the wild by an unknown threat actor."
        ),
    )
    src_second_mdr = _article(
        2,
        source="Redwood IR",
        link="https://redwood-ir.example/alerts/54001",
        title="Redwood Alert",
        content=(
            f"{cve} is actively exploited in the wild against perimeter gateways. "
            f"Exploitation of {cve} is not unconfirmed and is no longer unconfirmed. "
            f"There is no confirmed exploit mitigation for {cve} yet."
        ),
    )
    stance = classify_finding_source_stances([src_unknown_actor, src_second_mdr], [cve])
    assert stance.classification == STANCE_CORROBORATED_INDEPENDENT
    assert stance.contradicting_claims == ()
    assert len(stance.affirmative_claims) == 2

    # Also verify "no evidence of an exploit mitigation" never triggers denial.
    src_mitigation = _article(
        3,
        source="Defense Desk",
        link="https://defense-desk.example/alerts/54001",
        title="Mitigation Status",
        content=(
            f"{cve} is actively exploited in the wild. "
            f"No evidence of an exploit mitigation exists for {cve}."
        ),
    )
    mitigation_stance = classify_finding_source_stances(
        [src_unknown_actor, src_mitigation], [cve]
    )
    assert mitigation_stance.classification == STANCE_CORROBORATED_INDEPENDENT
    assert mitigation_stance.contradicting_claims == ()


def test_echo_clustering_hardening_subdomains_tracking_params_and_verbatim_body():
    cve = "CVE-2026-55001"
    # 1) Subdomain apex/registrable domain clustering (standard + multi-label suffix).
    sub_a = _article(
        1,
        source="Vendor Blog",
        link="https://blog.vendor-sec.example/posts/55001",
        title="Vendor Blog Post",
        content=f"Vendor Blog observes {cve} is actively exploited in the wild.",
    )
    sub_b = _article(
        2,
        source="Vendor PSIRT",
        link="https://psirt.vendor-sec.example/advisories/55001",
        title="Vendor PSIRT Bulletin",
        content=f"Vendor PSIRT confirms {cve} is actively exploited in the wild.",
    )
    sub_stance = classify_finding_source_stances([sub_a, sub_b], [cve])
    assert sub_stance.classification == STANCE_SINGLE_OR_ECHO_SOURCE
    assert sub_stance.independent_source_count == 1

    uk_a = _article(
        3,
        source="UK Vendor Blog",
        link="https://blog.vendor-sec.co.uk/posts/55001",
        title="UK Blog",
        content=f"UK Blog reports {cve} is actively exploited in the wild.",
    )
    uk_b = _article(
        4,
        source="UK Vendor PSIRT",
        link="https://psirt.vendor-sec.co.uk/advisories/55001",
        title="UK PSIRT",
        content=f"UK PSIRT confirms {cve} is actively exploited in the wild.",
    )
    uk_same_stance = classify_finding_source_stances([uk_a, uk_b], [cve])
    assert uk_same_stance.classification == STANCE_SINGLE_OR_ECHO_SOURCE
    assert uk_same_stance.independent_source_count == 1

    uk_indep_b = _article(
        5,
        source="Distinct UK MDR",
        link="https://research.other-mdr.co.uk/telemetry/55001",
        title="Distinct UK Telemetry",
        content=f"Other MDR telemetry confirms {cve} is actively exploited in the wild.",
    )
    uk_indep_stance = classify_finding_source_stances([uk_a, uk_indep_b], [cve])
    assert uk_indep_stance.classification == STANCE_CORROBORATED_INDEPENDENT
    assert uk_indep_stance.independent_source_count == 2

    # 2) Upstream URL echo-equivalence: http/https, www, trailing slash, tracking params.
    track_a = _article(
        6,
        source="Wire Alpha",
        link="https://wire-alpha.example/news/55001",
        title="Alpha Recap",
        content=f"Wire Alpha notes {cve} is actively exploited in the wild.",
        source_links=[
            "http://www.primary-bulletin.example/advisories/55001/?utm_source=rss&fbclid=abc"
        ],
    )
    track_b = _article(
        7,
        source="Wire Beta",
        link="https://wire-beta.example/posts/55001",
        title="Beta Recap",
        content=f"Wire Beta reports {cve} is actively exploited in the wild.",
        source_links=[
            "https://primary-bulletin.example/advisories/55001?gclid=xyz&mc_cid=42&ref=home"
        ],
    )
    track_stance = classify_finding_source_stances([track_a, track_b], [cve])
    assert track_stance.classification == STANCE_SINGLE_OR_ECHO_SOURCE
    assert track_stance.independent_source_count == 1
    assert track_stance.shared_upstream_urls == (
        "https://primary-bulletin.example/advisories/55001",
    )

    # 3) Verbatim-identical normalized body text even when source_links is empty.
    wire_text = f"{cve} is actively exploited in the wild against perimeter gateways."
    synd_a = _article(
        8,
        source="Syndicate One",
        link="https://syndicate-one.example/item/55001",
        title="Syndicated 1",
        content=wire_text,
        source_links=[],
    )
    synd_b = _article(
        9,
        source="Syndicate Two",
        link="https://syndicate-two.example/item/55001",
        title="Syndicated 2",
        content="  " + wire_text.upper() + "\n",
        source_links=[],
    )
    synd_stance = classify_finding_source_stances([synd_a, synd_b], [cve])
    assert synd_stance.classification == STANCE_SINGLE_OR_ECHO_SOURCE
    assert synd_stance.independent_source_count == 1
