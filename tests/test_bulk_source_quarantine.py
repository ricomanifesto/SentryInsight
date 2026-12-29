"""Pre-scope bulk-source quarantine, cohort isolation, and 30-day connection guards."""

from __future__ import annotations

import copy
from datetime import date
import time

import pytest

from src.core.exploitation_prompt import build_exploitation_prompt
from src.core.report_artifact import parse_report_artifact
from src.core.reporting import reporting_key, resolve_reporting_keys
from src.core.reporting_connections import (
    MAX_SHARED_CVE_LABEL_TERMS,
    SourceConnection,
    collect_report_connections,
)
from src.core.source_coverage import (
    coverage_markdown,
    make_source_coverage,
    source_disposition,
)
from src.core.source_review import (
    ADVISORY_POLICY_VERSION,
    BULK_QUARANTINE_REASONS,
    HARD_REASONS,
    MAX_PACKET_BYTES,
    MAX_SOURCE_CONTENT_CHARS,
    MAX_SOURCE_CVES,
    POLICY_VERSION,
    POLICY_VERSIONS,
    SourceReviewError,
    canonical_json,
    digest,
    prepare_source_review,
    validate_review_packet,
)
from src.core.validation_diagnostics import (
    SOURCE_CODES,
    WORKFLOW_CODES,
    validation_diagnostic,
)
from test_unresolved_versions import raw_report
from test_version_references import ABSENT, source, with_version_state


def _by_slug(plan) -> dict[str, dict]:
    return {row["url"].rsplit("/", 1)[-1]: row for row in plan.packet["sources"]}


def _rehash(packet: dict) -> dict:
    packet["plan_id"] = digest({k: v for k, v in packet.items() if k != "plan_id"})
    return packet


def _make_catalog_rollup(
    slug: str,
    *,
    cve_start: int,
    cve_count: int,
    link_count: int,
    target_bytes: int,
    extra_cves: tuple[str, ...] = (),
) -> dict:
    cves = list(extra_cves)
    next_id = cve_start
    while len(cves) < cve_count:
        candidate = f"CVE-2026-{next_id:05d}"
        if candidate not in cves:
            cves.append(candidate)
        next_id += 1
    lines = [
        f"Monthly rollup entry {index}: {cve} tracked in vendor security bulletin table."
        for index, cve in enumerate(cves, start=1)
    ]
    body = "\n".join(lines)
    if len(body) < target_bytes:
        filler = " Additional catalog metadata row."
        repeats = ((target_bytes - len(body)) // len(filler)) + 1
        body = body + ("\n" + filler * repeats)
    article = source(body, slug)
    article["title"] = f"Monthly Security Rollup {slug}"
    article["source_links"] = [
        f"https://vendor.example/bulletin/{slug}/{index}" for index in range(link_count)
    ]
    return article


def _make_feed_dump(slug: str, *, cves: tuple[str, ...], char_count: int) -> dict:
    prefix = (
        "Collapsed advisory paragraph covering " + ", ".join(cves) + ". "
        if cves
        else "Collapsed advisory paragraph. "
    )
    unit = "Advisory detail block describing telemetry and catalog metadata. "
    repeats = ((char_count - len(prefix)) // len(unit)) + 1
    body = (prefix + unit * repeats)[:char_count]
    article = source(body, slug)
    article["title"] = "ICS Advisory Feed Summary"
    article["content_kind"] = "feed"
    return article


def _make_schema5_report(
    *,
    report_date: str,
    articles: list[dict],
    cited_indices: tuple[int, ...] = (0,),
    advisory: bool = True,
    finding_title: str = "Tracked Vulnerability Finding",
    cves: tuple[str, ...] = (),
) -> str:
    plan = prepare_source_review(articles, advisory=advisory)
    cited = [reporting_key(articles[i]["link"]) for i in cited_indices]
    coverage = make_source_coverage(plan.packet, cited)
    body = resolve_reporting_keys(
        with_version_state(raw_report(cited, ABSENT), "not_stated"),
        plan.eligible_catalog,
    )
    body = body.replace("### Synthetic campaign", f"### {finding_title}", 1)
    if cves:
        body = body.replace(
            "- **Action**: monitor",
            f"- **Action**: monitor\n- **CVE IDs**: {', '.join(cves)}",
            1,
        )
    header = (
        f"---\nschema_version: 5\nreport_date: {report_date}\n"
        f"generated_at: {report_date}T12:00:00Z\n"
        f"digest_issue_url: https://sentrydigest.ricomanifesto.com/archive/{report_date}/\n"
        f"source_coverage: {canonical_json(coverage)}\n---\n"
    )
    return header + body.rstrip() + "\n\n" + coverage_markdown(coverage)


def test_bulk_quarantine_constants_and_diagnostic_codes():
    assert MAX_SOURCE_CVES == 64
    assert MAX_SOURCE_CONTENT_CHARS == 65_536
    assert BULK_QUARANTINE_REASONS == frozenset(
        {"source_cve_limit_exceeded", "source_content_limit_exceeded"}
    )
    assert BULK_QUARANTINE_REASONS <= HARD_REASONS
    assert BULK_QUARANTINE_REASONS <= SOURCE_CODES
    assert BULK_QUARANTINE_REASONS <= WORKFLOW_CODES
    assert POLICY_VERSION == 1
    assert ADVISORY_POLICY_VERSION == 4
    assert POLICY_VERSIONS == frozenset({1, 2, 3, 4})
    for code in sorted(BULK_QUARANTINE_REASONS):
        diag = validation_diagnostic("source_review", SourceReviewError(code))
        assert diag["codes"] == [code]


@pytest.mark.wall_clock
def test_production_shaped_bulk_rollups_quarantined_and_isolated_in_advisory_mode():
    shared_rollup_cve = "CVE-2026-10001"
    shared_feed_cve = "CVE-2026-20001"
    feed_cves = tuple(f"CVE-2026-{20001 + i:05d}" for i in range(17))

    rollup_a = _make_catalog_rollup(
        "rollup-a",
        cve_start=10001,
        cve_count=1329,
        link_count=1339,
        target_bytes=116_000,
        extra_cves=(shared_rollup_cve,),
    )
    rollup_b = _make_catalog_rollup(
        "rollup-b",
        cve_start=11000,
        cve_count=1541,
        link_count=2117,
        target_bytes=252_000,
        extra_cves=(shared_rollup_cve,),
    )
    feed_dump = _make_feed_dump("feed-dump", cves=feed_cves, char_count=170_082)
    peer_rollup = source(
        f"{shared_rollup_cve} is actively exploited in Gateway appliances.",
        "zero-day-rollup-peer",
    )
    peer_feed = source(
        f"{shared_feed_cve} is actively exploited in industrial controllers.",
        "zero-day-feed-peer",
    )
    independent = source(
        "CVE-2026-99991 is actively exploited in Edge routers.",
        "zero-day-independent",
    )

    articles = [rollup_a, rollup_b, feed_dump, peer_rollup, peer_feed, independent]
    started = time.monotonic()
    plan = prepare_source_review(articles, advisory=True)
    elapsed = time.monotonic() - started

    assert elapsed < 10.0
    assert plan.packet["policy_version"] == ADVISORY_POLICY_VERSION
    packet_size = len(canonical_json(plan.packet).encode())
    assert packet_size < MAX_PACKET_BYTES

    rows = _by_slug(plan)
    scopes_by_id = {scope["id"]: scope for scope in plan.packet["scopes"]}

    for slug, expected_reasons, expected_cves, expected_links in (
        (
            "rollup-a",
            ["source_content_limit_exceeded", "source_cve_limit_exceeded"],
            1329,
            1339,
        ),
        (
            "rollup-b",
            ["source_content_limit_exceeded", "source_cve_limit_exceeded"],
            1541,
            2117,
        ),
        ("feed-dump", ["source_content_limit_exceeded"], 17, 0),
    ):
        row = rows[slug]
        assert row["direct_state"] == "source_rejected"
        assert row["state"] == "source_rejected"
        assert row["reason_codes"] == expected_reasons
        assert row["origin_keys"] == [row["key"]]
        assert row["cohort_keys"] == [row["key"]]
        assert row["detail_evidence_sha256"] == digest([])
        assert len(row["cves"]) == expected_cves
        assert len(row["links"]) == expected_links
        assert len(row["scope_ids"]) == 1
        scope = scopes_by_id[row["scope_ids"][0]]
        assert scope["cves"] == []
        assert scope["source_keys"] == [row["key"]]
        assert scope["state"] == "blocked"
        assert scope["reason_codes"] == expected_reasons
        assert scope["evidence_sha256"] == digest(
            {
                "bulk_quarantine": row["key"],
                "content_sha256": row["content_sha256"],
                "reason_codes": expected_reasons,
            }
        )

    expected_eligible = {
        rows["zero-day-rollup-peer"]["key"],
        rows["zero-day-feed-peer"]["key"],
        rows["zero-day-independent"]["key"],
    }
    assert set(plan.eligible_keys) == expected_eligible
    for slug in ("zero-day-rollup-peer", "zero-day-feed-peer", "zero-day-independent"):
        row = rows[slug]
        assert row["state"] == "eligible"
        assert row["direct_state"] == "eligible"
        assert row["origin_keys"] == []
        assert row["cohort_keys"] == [row["key"]]

    prompt = build_exploitation_prompt(plan)
    # Conservative 4 chars/token upper-bound check well under 20,000 tokens.
    assert len(prompt) // 4 < 20_000
    assert "Monthly rollup entry 1:" not in prompt
    assert "Collapsed advisory paragraph covering" not in prompt
    assert shared_rollup_cve in prompt
    assert shared_feed_cve in prompt
    assert "CVE-2026-99991" in prompt

    coverage = make_source_coverage(plan.packet, list(plan.eligible_keys))
    assert coverage["counts"] == {
        "input_sources": 6,
        "eligible_sources": 3,
        "cited_sources": 3,
        "review_required_sources": 0,
        "rejected_sources": 3,
        "unrepresented_eligible_sources": 0,
    }
    rendered_coverage = coverage_markdown(coverage)
    assert rendered_coverage.count("Rejected by source validation") == 3
    assert rendered_coverage.count("Cited in validated findings") == 3

    # Forged dispositions, cohorts, origins, or policy_version swaps must fail.
    forged_state = copy.deepcopy(plan.packet)
    for row in forged_state["sources"]:
        if row["key"] == rows["rollup-a"]["key"]:
            row["state"] = "eligible"
            row["origin_keys"] = []
    with pytest.raises(SourceReviewError):
        validate_review_packet(_rehash(forged_state))

    forged_cohort = copy.deepcopy(plan.packet)
    for row in forged_cohort["sources"]:
        if row["key"] == rows["rollup-a"]["key"]:
            row["cohort_keys"] = sorted(
                [rows["rollup-a"]["key"], rows["zero-day-rollup-peer"]["key"]]
            )
    with pytest.raises(SourceReviewError):
        validate_review_packet(_rehash(forged_cohort))

    forged_policy = copy.deepcopy(plan.packet)
    forged_policy["policy_version"] = POLICY_VERSION
    with pytest.raises(SourceReviewError):
        validate_review_packet(_rehash(forged_policy))


def test_strict_mode_closes_shared_cve_cohort_across_bulk_quarantined_sources():
    shared_rollup_cve = "CVE-2026-10001"
    shared_feed_cve = "CVE-2026-20001"
    feed_cves = tuple(f"CVE-2026-{20001 + i:05d}" for i in range(17))

    rollup_a = _make_catalog_rollup(
        "rollup-a",
        cve_start=10001,
        cve_count=1329,
        link_count=1339,
        target_bytes=116_000,
        extra_cves=(shared_rollup_cve,),
    )
    rollup_b = _make_catalog_rollup(
        "rollup-b",
        cve_start=11000,
        cve_count=1541,
        link_count=2117,
        target_bytes=252_000,
        extra_cves=(shared_rollup_cve,),
    )
    feed_dump = _make_feed_dump("feed-dump", cves=feed_cves, char_count=170_082)
    peer_rollup = source(
        f"{shared_rollup_cve} is actively exploited in Gateway appliances.",
        "zero-day-rollup-peer",
    )
    peer_feed = source(
        f"{shared_feed_cve} is actively exploited in industrial controllers.",
        "zero-day-feed-peer",
    )

    plan = prepare_source_review(
        [rollup_a, rollup_b, feed_dump, peer_rollup, peer_feed], advisory=False
    )
    assert plan.packet["policy_version"] == POLICY_VERSION
    assert plan.eligible_keys == ()
    assert len(canonical_json(plan.packet).encode()) < MAX_PACKET_BYTES

    rows = _by_slug(plan)
    assert rows["zero-day-rollup-peer"]["direct_state"] == "eligible"
    assert rows["zero-day-rollup-peer"]["state"] == "source_rejected"
    assert rows["rollup-a"]["key"] in rows["zero-day-rollup-peer"]["origin_keys"]
    assert rows["rollup-b"]["key"] in rows["zero-day-rollup-peer"]["origin_keys"]
    assert (
        source_disposition(rows["zero-day-rollup-peer"], [])
        == "Held with related source evidence"
    )
    assert source_disposition(rows["rollup-a"], []) == "Rejected by source validation"

    assert rows["zero-day-feed-peer"]["direct_state"] == "eligible"
    assert rows["zero-day-feed-peer"]["state"] == "source_rejected"
    assert rows["feed-dump"]["key"] in rows["zero-day-feed-peer"]["origin_keys"]

    # Swapping a strict packet to advisory without recomputing dispositions must fail.
    forged_policy = copy.deepcopy(plan.packet)
    forged_policy["policy_version"] = ADVISORY_POLICY_VERSION
    with pytest.raises(SourceReviewError):
        validate_review_packet(_rehash(forged_policy))


def test_advisory_mode_still_closes_cohorts_among_non_bulk_sources():
    cve_a = "CVE-2026-30001"
    bulk = _make_catalog_rollup(
        "bulk",
        cve_start=30001,
        cve_count=70,
        link_count=10,
        target_bytes=5_000,
        extra_cves=(cve_a,),
    )
    hard_bad = source(
        "Affected versions: Gateway 7\n\n"
        "Affected versions: users of Gateway 7 are not affected",
        "hard-bad",
    )
    hard_bad["cves"] = [cve_a]
    peer = source(f"{cve_a} is actively exploited.", "peer")
    independent = source("CVE-2026-39999 is actively exploited.", "independent")

    plan = prepare_source_review([bulk, hard_bad, peer, independent], advisory=True)
    rows = _by_slug(plan)
    assert rows["bulk"]["cohort_keys"] == [rows["bulk"]["key"]]
    assert rows["bulk"]["state"] == "source_rejected"
    assert rows["hard-bad"]["state"] == "source_rejected"
    assert rows["peer"]["direct_state"] == "eligible"
    assert rows["peer"]["state"] == "source_rejected"
    assert rows["peer"]["origin_keys"] == [rows["hard-bad"]["key"]]
    assert rows["bulk"]["key"] not in rows["peer"]["cohort_keys"]
    assert rows["peer"]["cohort_keys"] == sorted(
        [rows["hard-bad"]["key"], rows["peer"]["key"]]
    )
    assert plan.eligible_keys == (rows["independent"]["key"],)


def test_strict_mode_transitive_closure_vs_advisory_isolation_across_bulk_source():
    cve_a = "CVE-2026-31001"
    cve_b = "CVE-2026-31002"
    bulk = _make_catalog_rollup(
        "bulk",
        cve_start=31001,
        cve_count=70,
        link_count=5,
        target_bytes=5_000,
        extra_cves=(cve_a,),
    )
    bridge = source(f"{cve_a} and {cve_b} are actively exploited.", "bridge")
    peer = source(f"{cve_b} is actively exploited.", "peer")
    independent = source("CVE-2026-39998 is actively exploited.", "independent")

    strict_plan = prepare_source_review(
        [bulk, bridge, peer, independent], advisory=False
    )
    strict_rows = _by_slug(strict_plan)
    assert strict_plan.eligible_keys == (strict_rows["independent"]["key"],)
    assert strict_rows["peer"]["direct_state"] == "eligible"
    assert strict_rows["peer"]["state"] == "source_rejected"
    assert strict_rows["peer"]["origin_keys"] == [strict_rows["bulk"]["key"]]
    assert strict_rows["peer"]["cohort_keys"] == sorted(
        [
            strict_rows["bulk"]["key"],
            strict_rows["bridge"]["key"],
            strict_rows["peer"]["key"],
        ]
    )

    advisory_plan = prepare_source_review(
        [bulk, bridge, peer, independent], advisory=True
    )
    advisory_rows = _by_slug(advisory_plan)
    assert advisory_rows["bulk"]["cohort_keys"] == [advisory_rows["bulk"]["key"]]
    assert set(advisory_plan.eligible_keys) == {
        advisory_rows["bridge"]["key"],
        advisory_rows["peer"]["key"],
        advisory_rows["independent"]["key"],
    }


@pytest.mark.parametrize("limit_kind", ["cve_limit", "content_limit"])
def test_bulk_quarantined_reference_provider_cannot_alter_eligible_peer_identity(
    limit_kind,
):
    if limit_kind == "cve_limit":
        bulk = _make_catalog_rollup(
            "bulk-ref",
            cve_start=40001,
            cve_count=MAX_SOURCE_CVES + 1,
            link_count=0,
            target_bytes=1_000,
        )
    else:
        bulk = _make_feed_dump(
            "bulk-ref",
            cves=("CVE-2026-60001", "CVE-2026-60002"),
            char_count=MAX_SOURCE_CONTENT_CHARS + 1,
        )
    bulk["content"] += "\n\n[ref]: https://example.test/reference"
    peer = source("A service advisory.", "peer")
    peer["title"] = "CVE-[2026][ref]-1234"

    with pytest.raises(SourceReviewError, match="review_selection_changed_evidence"):
        prepare_source_review([peer, bulk], advisory=True)


def test_exact_cve_count_threshold_64_vs_65():
    at_limit = _make_catalog_rollup(
        "at-64",
        cve_start=50001,
        cve_count=MAX_SOURCE_CVES,
        link_count=0,
        target_bytes=1_000,
    )
    over_limit = _make_catalog_rollup(
        "at-65",
        cve_start=51001,
        cve_count=MAX_SOURCE_CVES + 1,
        link_count=0,
        target_bytes=1_000,
    )

    for advisory in (False, True):
        plan_ok = prepare_source_review([at_limit], advisory=advisory)
        assert len(plan_ok.eligible_keys) == 1
        assert plan_ok.packet["sources"][0]["state"] == "eligible"
        assert len(plan_ok.packet["sources"][0]["cves"]) == MAX_SOURCE_CVES

        plan_over = prepare_source_review([over_limit], advisory=advisory)
        assert plan_over.eligible_keys == ()
        row = plan_over.packet["sources"][0]
        assert row["state"] == "source_rejected"
        assert row["reason_codes"] == ["source_cve_limit_exceeded"]
        assert len(row["scope_ids"]) == 1
        assert len(plan_over.packet["scopes"]) == 1

    # A 65th distinct CVE supplied via source_links also trips the CVE bound.
    link_pushed = copy.deepcopy(at_limit)
    link_pushed["link"] = "https://example.test/link-pushed-65"
    link_pushed["source_links"] = ["https://vendor.example/advisory/CVE-2026-59999"]
    plan_link_pushed = prepare_source_review([link_pushed], advisory=True)
    assert plan_link_pushed.eligible_keys == ()
    assert plan_link_pushed.packet["sources"][0]["reason_codes"] == [
        "source_cve_limit_exceeded"
    ]


def test_exact_content_length_threshold_65536_vs_65537():
    at_limit = _make_feed_dump(
        "at-65536",
        cves=("CVE-2026-60001", "CVE-2026-60002"),
        char_count=MAX_SOURCE_CONTENT_CHARS,
    )
    over_limit = _make_feed_dump(
        "at-65537",
        cves=("CVE-2026-60001", "CVE-2026-60002"),
        char_count=MAX_SOURCE_CONTENT_CHARS + 1,
    )
    over_limit_zero_cve = _make_feed_dump(
        "over-0-cve",
        cves=(),
        char_count=MAX_SOURCE_CONTENT_CHARS + 1,
    )
    over_limit_one_cve = _make_feed_dump(
        "over-1-cve",
        cves=("CVE-2026-60003",),
        char_count=MAX_SOURCE_CONTENT_CHARS + 1,
    )
    assert len(at_limit["content"]) == MAX_SOURCE_CONTENT_CHARS
    assert len(over_limit["content"]) == MAX_SOURCE_CONTENT_CHARS + 1
    assert len(over_limit_zero_cve["content"]) == MAX_SOURCE_CONTENT_CHARS + 1
    assert len(over_limit_one_cve["content"]) == MAX_SOURCE_CONTENT_CHARS + 1

    for advisory in (False, True):
        plan_ok = prepare_source_review([at_limit], advisory=advisory)
        assert len(plan_ok.eligible_keys) == 1
        assert plan_ok.packet["sources"][0]["state"] == "eligible"

        plan_over = prepare_source_review([over_limit], advisory=advisory)
        assert plan_over.eligible_keys == ()
        row = plan_over.packet["sources"][0]
        assert row["state"] == "source_rejected"
        assert row["reason_codes"] == ["source_content_limit_exceeded"]
        assert len(row["scope_ids"]) == 1
        assert len(plan_over.packet["scopes"]) == 1

        for single_scope in (over_limit_zero_cve, over_limit_one_cve):
            plan_single = prepare_source_review([single_scope], advisory=advisory)
            assert len(plan_single.eligible_keys) == 1
            assert plan_single.packet["sources"][0]["state"] == "eligible"
            assert plan_single.packet["sources"][0]["reason_codes"] == []


def test_large_link_list_alone_does_not_trigger_bulk_quarantine():
    article = source("CVE-2026-70001 is actively exploited.", "many-links")
    article["source_links"] = [
        f"https://vendor.example/ref/{index}" for index in range(1366)
    ]
    plan = prepare_source_review([article], advisory=True)
    assert len(plan.eligible_keys) == 1
    assert plan.packet["sources"][0]["state"] == "eligible"
    assert len(plan.packet["sources"][0]["links"]) == 1366


def test_collect_report_connections_ignores_bulk_quarantined_body_cves():
    body_only_cve = "CVE-2026-80005"
    explicit_meta_cve = "CVE-2026-88888"

    prior_cited = source("CVE-2026-80001 is actively exploited.", "prior-cited")
    prior_cited["title"] = "Vendor discloses Gateway flaw CVE-2026-80001"
    prior_cited["link"] = "https://news.example.org/gateway-initial"

    prior_bulk = _make_catalog_rollup(
        "prior-bulk",
        cve_start=80002,
        cve_count=1500,
        link_count=50,
        target_bytes=120_000,
        extra_cves=(body_only_cve, explicit_meta_cve),
    )
    prior_bulk["title"] = "Monthly Vendor Patch Rollup"
    prior_bulk["link"] = "https://news.example.org/monthly-patch-rollup"
    prior_bulk["cves"] = [explicit_meta_cve]

    prior_md = _make_schema5_report(
        report_date="2026-11-20",
        articles=[prior_cited, prior_bulk],
        cited_indices=(0,),
        advisory=True,
        finding_title="Gateway Exploitation (CVE-2026-80001)",
        cves=("CVE-2026-80001",),
    )

    current_body_cve_peer = source(
        f"{body_only_cve} is actively exploited in routers.", "current-body-peer"
    )
    current_body_cve_peer["title"] = f"Active exploitation of {body_only_cve}"
    current_body_cve_peer["link"] = "https://example.com/current-body-peer"

    current_meta_cve_peer = source(
        f"{explicit_meta_cve} is actively exploited in servers.", "current-meta-peer"
    )
    current_meta_cve_peer["title"] = f"Follow-up on {explicit_meta_cve}"
    current_meta_cve_peer["link"] = "https://example.com/current-meta-peer"

    current_md = _make_schema5_report(
        report_date="2026-11-25",
        articles=[current_body_cve_peer, current_meta_cve_peer],
        cited_indices=(0, 1),
        advisory=True,
        finding_title=f"Router Exploitation ({body_only_cve})",
        cves=(body_only_cve,),
    )

    prior_artifact = parse_report_artifact(prior_md)
    current_artifact = parse_report_artifact(current_md)
    connections = collect_report_connections(current_artifact, [prior_artifact])

    body_peer_key = reporting_key(current_body_cve_peer["link"])
    meta_peer_key = reporting_key(current_meta_cve_peer["link"])

    assert body_peer_key not in connections.connections_by_source
    assert meta_peer_key in connections.connections_by_source
    [meta_conn] = connections.connections_by_source[meta_peer_key]
    assert meta_conn.basis == "same_cve"
    assert meta_conn.shared_terms == (explicit_meta_cve,)


def test_basis_detail_label_preserves_up_to_sixteen_and_bounds_more_than_sixteen_cves():
    def _make_conn(shared_terms: tuple[str, ...]) -> SourceConnection:
        return SourceConnection(
            source_key="source-aaaaaaaaaaaa",
            source_url="https://example.com/current",
            source_title="Current",
            source_publisher="Publisher",
            target_key="source-bbbbbbbbbbbb",
            target_url="https://example.com/prior",
            target_title="Prior",
            target_publisher="Publisher",
            target_report_date=date(2026, 11, 20),
            target_anchor="source-coverage-and-review",
            target_cited_in_finding=False,
            basis="same_cve",
            epistemic_label="Direct match on shared CVE identifier",
            days_apart=5,
            shared_terms=shared_terms,
            corroborating_terms=(),
        )

    assert MAX_SHARED_CVE_LABEL_TERMS == 16
    assert _make_conn(("CVE-2026-0001",)).basis_detail_label == (
        "shared CVE (CVE-2026-0001)"
    )
    eight = tuple(f"CVE-2026-{i:04d}" for i in range(1, 9))
    assert _make_conn(eight).basis_detail_label == f"shared CVE ({', '.join(eight)})"
    sixteen = tuple(f"CVE-2026-{i:04d}" for i in range(1, 17))
    assert (
        _make_conn(sixteen).basis_detail_label == f"shared CVE ({', '.join(sixteen)})"
    )
    seventeen = (*sixteen, "CVE-2026-0017")
    assert (
        _make_conn(seventeen).basis_detail_label
        == f"shared CVE ({', '.join(sixteen)}, +1 more)"
    )
    twenty_four = tuple(f"CVE-2026-{i:04d}" for i in range(1, 25))
    assert (
        _make_conn(twenty_four).basis_detail_label
        == f"shared CVE ({', '.join(sixteen)}, +8 more)"
    )
