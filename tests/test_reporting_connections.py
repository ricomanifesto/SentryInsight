"""Unit, contract conformance, and site-build tests for 30-day source connections."""

from __future__ import annotations

import json
import re
import shutil
from datetime import date, datetime
from pathlib import Path

import pytest

from scripts.build_site import build_site, check_site
from scripts.build_static_artifact import REQUIRED_INPUTS, SNAPSHOT_FILES
from src.core.report_artifact import parse_report_artifact
from src.core.reporting import (
    normalize_reporting_url,
    reporting_key,
    resolve_reporting_keys,
)
from src.core.reporting_connections import (
    ConnectionItem,
    collect_report_connections,
    evaluate_connection,
    extract_editorial_links,
    load_connections_contract,
)
from src.core.source_coverage import coverage_markdown, make_source_coverage
from src.core.source_review import (
    MAX_SOURCE_CONTENT_CHARS,
    MAX_SOURCE_CVES,
    prepare_source_review,
)
from test_unresolved_versions import raw_report
from test_version_references import ABSENT, source, with_version_state

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "contracts" / "reporting-connections-v1.json"
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def _item_from_vector(entry: dict) -> ConnectionItem:
    published_raw = entry.get("published_at")
    published_at = (
        datetime.fromisoformat(published_raw.replace("Z", "+00:00"))
        if isinstance(published_raw, str) and published_raw
        else None
    )
    return ConnectionItem.from_fields(
        url=entry["url"],
        issue_date=date.fromisoformat(entry["issue_date"]),
        title=entry["title"],
        publisher=entry.get("source_name", "Example Security"),
        summary=entry.get("summary", ""),
        published_at=published_at,
        links=tuple(entry.get("referenced_urls", ())),
    )


@pytest.mark.parametrize(
    "vector",
    CONTRACT["test_vectors"]["connected"],
    ids=lambda v: v["name"],
)
def test_contract_connected_vectors(vector):
    contract = load_connections_contract()
    src = _item_from_vector(vector["source"])
    tgt = _item_from_vector(vector["target"])
    stats = vector.get("corpus_stats") or {}

    result = evaluate_connection(
        src,
        tgt,
        corpus_size=int(stats.get("corpus_size", 0)),
        anchor_doc_counts=stats.get("anchor_doc_counts"),
        contract=contract,
    )

    expected = vector["expected"]
    assert result.connected is True, result
    assert result.connection is not None
    assert result.connection.basis == expected["basis"]
    assert result.connection.days_apart == expected["days_apart"]
    assert list(result.connection.shared_terms) == expected["shared_terms"]
    for required_term in expected.get("required_corroborating_terms", ()):
        assert required_term in result.connection.corroborating_terms


@pytest.mark.parametrize(
    "vector",
    CONTRACT["test_vectors"]["abstained"],
    ids=lambda v: v["name"],
)
def test_contract_abstained_vectors(vector):
    contract = load_connections_contract()
    src = _item_from_vector(vector["source"])
    tgt = _item_from_vector(vector["target"])
    stats = vector.get("corpus_stats") or {}

    result = evaluate_connection(
        src,
        tgt,
        corpus_size=int(stats.get("corpus_size", 0)),
        anchor_doc_counts=stats.get("anchor_doc_counts"),
        contract=contract,
    )

    assert result.connected is False
    assert result.connection is None
    assert result.reason == vector["expected"]["reason"]


def test_extract_editorial_links_filters_ads_and_post_banner_related_widgets():
    source_url = (
        "https://www.bleepingcomputer.com/news/security/"
        "glinet-admits-using-reverse-shells-on-routers-during-breach-response/"
    )
    raw_links = [
        " HTTPS://WWW.BLEEPINGCOMPUTER.COM:443/news/security/hackers-exploit-glinet-cloud-flaw-to-infect-routers-kvm-devices/#body ",
        "https://www.wiz.io/lp/incident-response?utm_source=bleepingcomputer&utm_medium=display&utm_campaign=q2",
        "https://github.com/RemoteToHome-io/gl-security-incident-2026",
        "https://www.tines.com/webinars/ai/?utm_source=BleepingComputer&utm_medium=paid_media",
        "https://www.bleepingcomputer.com/news/security/whatsapp-blocks-logins-on-iphones/",
        "https://www.bleepingcomputer.com/news/security/unpatched-cacti-zero-day/",
    ]

    cleaned = extract_editorial_links(source_url, raw_links)

    assert cleaned == (
        "https://www.bleepingcomputer.com/news/security/hackers-exploit-glinet-cloud-flaw-to-infect-routers-kvm-devices/",
        "https://github.com/RemoteToHome-io/gl-security-incident-2026",
    )


def test_extract_editorial_links_keeps_non_same_host_links_after_display_ad():
    source_url = "https://news.example.org/2026/12/incident-update"
    raw_links = [
        "https://ads.example.net/promo?utm_medium=display",
        "https://vendor.example.com/advisory/2026-01",
        "https://news.example.org/2026/12/incident-update#self",
        "https://news.example.org/2026/11/initial-report",
    ]

    cleaned = extract_editorial_links(source_url, raw_links)

    assert cleaned == (
        "https://vendor.example.com/advisory/2026-01",
        "https://news.example.org/2026/11/initial-report",
    )


def test_cites_prior_source_normalizes_urls_and_ignores_ad_urls():
    src = ConnectionItem.from_fields(
        url="https://example.com/security/glinet-breach-response",
        issue_date=date(2026, 12, 6),
        title="GL.iNet admits using reverse shells on routers during breach response",
        publisher="Example Security",
        links=(
            "https://ads.example.com/promo?utm_medium=display",
            "HTTPS://EXAMPLE.COM:443/security/a/../glinet-cloud-flaw#top",
            "https://sponsor.example.com/webinar?utm_medium=paid_media",
            "https://example.com/security/unrelated-widget-story",
        ),
    )
    cited_target = ConnectionItem.from_fields(
        url="https://example.com/security/glinet-cloud-flaw",
        issue_date=date(2026, 11, 23),
        title="Hackers exploit GL.iNet cloud flaw to infect routers",
        publisher="Example Security",
    )
    widget_target = ConnectionItem.from_fields(
        url="https://example.com/security/unrelated-widget-story",
        issue_date=date(2026, 12, 2),
        title="Completely unrelated widget story about browsers",
        publisher="Example Security",
    )

    cited_eval = evaluate_connection(src, cited_target)
    widget_eval = evaluate_connection(src, widget_target)

    assert cited_eval.connected is True
    assert cited_eval.connection is not None
    assert cited_eval.connection.basis == "cites_prior_source"
    assert cited_eval.connection.days_apart == 13
    assert cited_eval.connection.shared_terms == (
        normalize_reporting_url(cited_target.url),
    )
    assert widget_eval.connected is False


def _make_schema5_report(
    *,
    report_date: str,
    articles: list[dict],
    cited_indices: tuple[int, ...] = (0,),
    advisory: bool = False,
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
        f"source_coverage: {json.dumps(coverage, sort_keys=True, separators=(',', ':'))}\n---\n"
    )
    return header + body.rstrip() + "\n\n" + coverage_markdown(coverage)


def test_site_build_projects_30d_connections_with_finding_and_coverage_anchors(
    tmp_path,
):
    prior_cited = source("A vendor advisory for CVE-2026-90001.", "prior-cited")
    prior_cited["title"] = "Vendor discloses critical FlawCo CVE-2026-90001"
    prior_cited["link"] = "https://news.example.org/flawco-initial"

    prior_glinet_bc = source("Cloud router incident details.", "glinet-bc")
    prior_glinet_bc["source"] = "Bleeping Computer"
    prior_glinet_bc["title"] = (
        "Hackers exploit GL.iNet cloud flaw to infect routers, KVM devices"
    )
    prior_glinet_bc["link"] = (
        "https://www.bleepingcomputer.com/news/security/"
        "hackers-exploit-glinet-cloud-flaw-to-infect-routers-kvm-devices/"
    )

    prior_glinet_thn = source("GoodCloud router malware report.", "glinet-thn")
    prior_glinet_thn["source"] = "The Hacker News"
    prior_glinet_thn["title"] = (
        "Hackers Exploited GL.iNet Cloud Flaw to Install Malware on Routers and KVM Devices"
    )
    prior_glinet_thn["link"] = (
        "https://thehackernews.com/2026/11/hackers-exploited-glinet-cloud-flaw.html"
    )

    prior_old = source("Stale advisory beyond 30 days.", "too-old")
    prior_old["title"] = "GL.iNet older router advisory from October"
    prior_old["link"] = "https://news.example.org/glinet-october-old"

    current_cited = source("Follow-up advisory for CVE-2026-90001.", "current-cited")
    current_cited["title"] = "Active exploitation of FlawCo CVE-2026-90001 observed"
    current_cited["link"] = "https://example.com/flawco-followup"

    current_glinet = source("Vendor breach response update.", "glinet-followup")
    current_glinet["source"] = "Bleeping Computer"
    current_glinet["title"] = (
        "GL.iNet admits using reverse shells on routers during breach response"
    )
    current_glinet["link"] = (
        "https://www.bleepingcomputer.com/news/security/"
        "glinet-admits-using-reverse-shells-on-routers-during-breach-response/"
    )
    current_glinet["source_links"] = [
        prior_glinet_bc["link"],
        "https://www.wiz.io/lp/ad?utm_medium=display",
    ]

    prior_23_md = _make_schema5_report(
        report_date="2026-11-23",
        articles=[prior_cited, prior_glinet_bc, prior_glinet_thn],
        cited_indices=(0,),
        finding_title="FlawCo Remote Execution (CVE-2026-90001)",
        cves=("CVE-2026-90001",),
    )
    prior_old_md = _make_schema5_report(
        report_date="2026-11-05",
        articles=[prior_old],
        cited_indices=(0,),
        finding_title="October Unrelated Finding",
    )
    current_md = _make_schema5_report(
        report_date="2026-12-06",
        articles=[current_cited, current_glinet],
        cited_indices=(0,),
        finding_title="FlawCo Active Exploitation (CVE-2026-90001)",
        cves=("CVE-2026-90001",),
    )

    output = tmp_path / "site"
    reports = output / "reports"
    reports.mkdir(parents=True)
    (reports / "2026-11-23.md").write_text(prior_23_md, encoding="utf-8")
    (reports / "2026-11-05.md").write_text(prior_old_md, encoding="utf-8")
    report_path = tmp_path / "index.md"
    report_path.write_text(current_md, encoding="utf-8")

    build_site(
        report_path=report_path,
        output_path=output,
        template_path=ROOT / "site",
    )

    page = (output / "index.html").read_text(encoding="utf-8")
    archive = (reports / "index.html").read_text(encoding="utf-8")
    dated_23 = (reports / "2026-11-23.html").read_text(encoding="utf-8")

    # Cited prior source resolves directly to the finding anchor on 2026-11-23.
    assert (
        'href="reports/2026-11-23.html#flawco-remote-execution-cve-2026-90001"' in page
    )
    assert 'id="flawco-remote-execution-cve-2026-90001"' in dated_23

    # Unrepresented CVE-less GL.iNet source links to 2026-11-23 coverage section.
    assert 'href="reports/2026-11-23.html#source-coverage-and-review"' in page
    assert "cites earlier report source" in page
    assert "related 30-day thread · shared terms: GL.iNet" in page
    assert "13 days earlier" in page

    # 31-day-old report is strictly outside the 30-day window.
    assert "2026-11-05.html" not in page
    assert "glinet-october-old" not in page

    # Dedicated section on current page and archive index; dated archive unchanged.
    assert 'id="related-30d-source-threads"' in page
    assert 'id="source-connections-30d"' in archive
    assert 'id="related-30d-source-threads"' not in dated_23

    # Finding counts remain strictly grounded in validated findings only.
    manifest = json.loads((output / "current-findings.json").read_text())
    assert manifest["finding_count"] == 1
    assert (
        check_site(
            report_path=report_path, output_path=output, template_path=ROOT / "site"
        )
        == []
    )


def test_real_committed_reports_surface_glinet_13_day_connection(tmp_path):
    dec6_report_path = ROOT / "reports" / "2026-12-06.md"
    current = parse_report_artifact(dec6_report_path.read_text(encoding="utf-8"))
    archived = [
        parse_report_artifact(path.read_text(encoding="utf-8"))
        for path in sorted((ROOT / "reports").glob("????-??-??.md"))
        if path.stem < "2026-12-06"
    ]

    result = collect_report_connections(current, archived)

    glinet_key = "source-2f1e07f4ee29"
    assert glinet_key in result.connections_by_source
    glinet_links = result.connections_by_source[glinet_key]
    by_target = {conn.target_key: conn for conn in glinet_links}
    assert "source-f7511684402b" in by_target
    bc_conn = by_target["source-f7511684402b"]
    assert bc_conn.basis == "cites_prior_source"
    assert bc_conn.days_apart == 13
    assert bc_conn.target_report_date == date(2026, 11, 23)
    assert bc_conn.target_anchor == "source-coverage-and-review"

    assert "source-8dee64bf666c" in by_target
    thn_conn = by_target["source-8dee64bf666c"]
    assert thn_conn.basis == "inferred_30d_thread"
    assert thn_conn.days_apart == 13
    assert thn_conn.target_report_date == date(2026, 11, 23)
    assert thn_conn.shared_terms == ("GL.iNet",)

    # Unrelated BleepingComputer "Related Articles" widget links must not pollute GL.iNet.
    assert "source-7818bac7e14a" not in by_target
    assert "source-9064d3864e25" not in by_target

    # Build a temporary copy of the real site and verify HTML rendering and anchor integrity.
    site = tmp_path / "real"
    shutil.copytree(
        ROOT / "reports",
        site / "reports",
        ignore=lambda _dir, names: [
            name
            for name in names
            if re.match(r"^\d{4}-\d{2}-\d{2}\.(md|html)$", name)
            and name[:10] >= "2026-12-06"
        ],
    )
    build_site(
        report_path=ROOT / "reports" / "2026-12-06.md",
        output_path=site,
        template_path=ROOT / "site",
    )
    rendered = (site / "index.html").read_text(encoding="utf-8")
    assert (
        "GL.iNet admits using reverse shells on routers during breach response"
        in rendered
    )
    assert 'href="reports/2026-11-23.html#source-coverage-and-review"' in rendered
    assert "13 days earlier" in rendered
    assert "cites earlier report source" in rendered
    assert "related 30-day thread · shared terms: GL.iNet" in rendered

    # Every relative HTML anchor emitted in the connections section resolves to an existing ID.
    section = rendered.split('id="source-coverage-and-review"', 1)[1]
    for target_file, anchor in re.findall(
        r'href="(reports/\d{4}-\d{2}-\d{2}\.html)#([^"]+)"', section
    ):
        target_html = (site / target_file).read_text(encoding="utf-8")
        assert f'id="{anchor}"' in target_html, (target_file, anchor)

    # Preserve exact 1-to-1 parity between #report-content h2/h3 and desktop/mobile TOC links.
    main_html = rendered.split('<main id="report-content"', 1)[1].split("</main>", 1)[0]
    content_heading_ids = re.findall(r'<h[23][^>]*\bid="([^"]+)"', main_html)
    assert len(content_heading_ids) == len(re.findall(r"<h[23]\b", main_html))
    desktop_nav = rendered.split('class="desktop-toc"', 1)[1].split("</nav>", 1)[0]
    mobile_nav = rendered.split('class="mobile-toc"', 1)[1].split("</nav>", 1)[0]
    desktop_toc_ids = re.findall(r'href="#([^"]+)"', desktop_nav)
    mobile_toc_ids = re.findall(r'href="#([^"]+)"', mobile_nav)
    assert desktop_toc_ids == content_heading_ids
    assert mobile_toc_ids == content_heading_ids

    threads_block = rendered.split('id="related-30d-source-threads"', 1)[1].split(
        "</div>", 1
    )[0]
    assert 'role="region"' in threads_block
    assert 'aria-labelledby="related-30d-source-threads-heading"' in threads_block
    assert 'id="related-30d-source-threads-heading"' in threads_block
    assert not re.search(r"<h[1-6]\b", threads_block)

    # Archive page preserves h1 -> h2 hierarchy with no skipped heading levels.
    archive_html = (site / "reports" / "index.html").read_text(encoding="utf-8")
    archive_connections = archive_html.split('id="source-connections-30d"', 1)[1].split(
        "</section>", 1
    )[0]
    assert '<h2 id="source-connections-30d-heading">' in archive_connections
    assert not re.search(r"<h[3-6]\b", archive_connections)


def test_schema5_archive_cache_preserves_connections_across_cold_and_warm_builds(
    tmp_path, monkeypatch
):
    cache_path = tmp_path / "cache" / "site-build-v3.json"
    monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(cache_path))

    prior_article = source("Cloud router incident details.", "glinet-bc")
    prior_article["source"] = "Bleeping Computer"
    prior_article["title"] = (
        "Hackers exploit GL.iNet cloud flaw to infect routers, KVM devices"
    )
    prior_article["link"] = (
        "https://www.bleepingcomputer.com/news/security/"
        "hackers-exploit-glinet-cloud-flaw-to-infect-routers-kvm-devices/"
    )
    current_article = source("Vendor breach response update.", "glinet-followup")
    current_article["source"] = "Bleeping Computer"
    current_article["title"] = (
        "GL.iNet admits using reverse shells on routers during breach response"
    )
    current_article["link"] = (
        "https://www.bleepingcomputer.com/news/security/"
        "glinet-admits-using-reverse-shells-on-routers-during-breach-response/"
    )
    current_article["source_links"] = [prior_article["link"]]

    prior_md = _make_schema5_report(report_date="2026-11-23", articles=[prior_article])
    current_md = _make_schema5_report(
        report_date="2026-12-06", articles=[current_article]
    )

    def _build(label: str) -> Path:
        out = tmp_path / label
        (out / "reports").mkdir(parents=True)
        (out / "reports" / "2026-11-23.md").write_text(prior_md, encoding="utf-8")
        md_path = tmp_path / f"{label}-index.md"
        md_path.write_text(current_md, encoding="utf-8")
        build_site(report_path=md_path, output_path=out, template_path=ROOT / "site")
        return out

    cold = _build("cold")
    warm = _build("warm")

    assert (cold / "index.html").read_bytes() == (warm / "index.html").read_bytes()
    assert (cold / "reports" / "index.html").read_bytes() == (
        warm / "reports" / "index.html"
    ).read_bytes()
    assert "cites earlier report source" in (warm / "index.html").read_text(
        encoding="utf-8"
    )


def _make_bulk_rollup_article(
    slug: str,
    *,
    cve_start: int,
    cve_count: int,
    extra_cves: tuple[str, ...] = (),
    metadata_cves: list[str] | None = None,
) -> dict:
    cves = list(extra_cves)
    next_id = cve_start
    while len(cves) < cve_count:
        candidate = f"CVE-2026-{next_id:05d}"
        if candidate not in cves:
            cves.append(candidate)
        next_id += 1
    body = "\n".join(
        f"Rollup row {idx}: {cve} tracked in monthly advisory table."
        for idx, cve in enumerate(cves, start=1)
    )
    article = source(body, slug)
    article["title"] = f"Monthly Patch Rollup {slug}"
    article["link"] = f"https://news.example.org/{slug}"
    article["cves"] = list(metadata_cves) if metadata_cves is not None else []
    return article


def _make_bulk_content_feed_article(
    slug: str, *, cves: tuple[str, ...], metadata_cves: list[str] | None = None
) -> dict:
    prefix = "Consolidated feed entries covering " + ", ".join(cves) + ". "
    unit = "Expanded advisory catalog metadata block for bulk feed ingestion. "
    target_chars = MAX_SOURCE_CONTENT_CHARS + 512
    repeats = ((target_chars - len(prefix)) // len(unit)) + 1
    body = (prefix + unit * repeats)[:target_chars]
    article = source(body, slug)
    article["title"] = f"Large Advisory Feed {slug}"
    article["link"] = f"https://news.example.org/{slug}"
    article["content_kind"] = "feed"
    article["cves"] = list(metadata_cves) if metadata_cves is not None else []
    return article


def test_schema5_archive_cache_preserves_bulk_quarantine_across_cold_warm_and_check(
    tmp_path, monkeypatch
):
    import scripts.build_site as site_builder

    cache_path = tmp_path / "cache" / "site-build-v3.json"
    monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(cache_path))

    empty_meta_body_cve = "CVE-2026-81005"
    headline_meta_cve = "CVE-2026-88888"
    other_rollup_body_cve = "CVE-2026-80005"
    feed_body_cve = "CVE-2026-82005"

    prior_cited = source("CVE-2026-80001 is actively exploited.", "prior-cited")
    prior_cited["title"] = "Vendor discloses Gateway flaw CVE-2026-80001"
    prior_cited["link"] = "https://news.example.org/gateway-initial"

    prior_rollup_empty_meta = _make_bulk_rollup_article(
        "patch-tuesday-rollup",
        cve_start=81001,
        cve_count=MAX_SOURCE_CVES + 40,
        extra_cves=(empty_meta_body_cve,),
        metadata_cves=[],
    )
    prior_rollup_with_meta = _make_bulk_rollup_article(
        "vendor-bulletin-rollup",
        cve_start=80002,
        cve_count=MAX_SOURCE_CVES + 40,
        extra_cves=(other_rollup_body_cve, headline_meta_cve),
        metadata_cves=[headline_meta_cve],
    )
    prior_bulk_feed = _make_bulk_content_feed_article(
        "ics-bulk-feed",
        cves=(feed_body_cve, "CVE-2026-82006"),
        metadata_cves=[],
    )

    prior_md = _make_schema5_report(
        report_date="2026-12-09",
        articles=[
            prior_cited,
            prior_rollup_empty_meta,
            prior_rollup_with_meta,
            prior_bulk_feed,
        ],
        cited_indices=(0,),
        advisory=True,
        finding_title="Gateway Exploitation (CVE-2026-80001)",
        cves=("CVE-2026-80001",),
    )

    current_empty_meta_peer = source(
        f"{empty_meta_body_cve} is actively exploited in firewalls.",
        "current-empty-meta-peer",
    )
    current_empty_meta_peer["title"] = f"Active attacks target {empty_meta_body_cve}"
    current_empty_meta_peer["link"] = "https://example.com/current-empty-meta-peer"

    current_other_body_peer = source(
        f"{other_rollup_body_cve} is actively exploited in routers.",
        "current-other-body-peer",
    )
    current_other_body_peer["title"] = f"Exploit activity hits {other_rollup_body_cve}"
    current_other_body_peer["link"] = "https://example.com/current-other-body-peer"

    current_feed_peer = source(
        f"{feed_body_cve} is actively exploited in controllers.",
        "current-feed-peer",
    )
    current_feed_peer["title"] = f"Field telemetry notes {feed_body_cve}"
    current_feed_peer["link"] = "https://example.com/current-feed-peer"

    current_meta_peer = source(
        f"{headline_meta_cve} is actively exploited in servers.",
        "current-meta-peer",
    )
    current_meta_peer["title"] = f"Follow-up advisory for {headline_meta_cve}"
    current_meta_peer["link"] = "https://example.com/current-meta-peer"

    current_md = _make_schema5_report(
        report_date="2026-12-10",
        articles=[
            current_empty_meta_peer,
            current_other_body_peer,
            current_feed_peer,
            current_meta_peer,
        ],
        cited_indices=(0, 1, 2, 3),
        advisory=True,
        finding_title=f"Edge Exploitation ({empty_meta_body_cve})",
        cves=(empty_meta_body_cve,),
    )

    def _build(label: str) -> tuple[Path, Path]:
        out = tmp_path / label
        (out / "reports").mkdir(parents=True)
        (out / "reports" / "2026-12-09.md").write_text(prior_md, encoding="utf-8")
        md_path = tmp_path / f"{label}-index.md"
        md_path.write_text(current_md, encoding="utf-8")
        build_site(report_path=md_path, output_path=out, template_path=ROOT / "site")
        return out, md_path

    cold, cold_md = _build("cold")
    assert cache_path.is_file()

    # check_site immediately after cold build hits the newly populated cache.
    assert (
        check_site(
            report_path=cold_md,
            output_path=cold,
            template_path=ROOT / "site",
        )
        == []
    )

    parse_calls: list[str] = []
    real_parse = site_builder.parse_report_artifact

    def spy_parse(text: str):
        parsed = real_parse(text)
        parse_calls.append(parsed.report_date.isoformat())
        return parsed

    monkeypatch.setattr(site_builder, "parse_report_artifact", spy_parse)

    warm, warm_md = _build("warm")
    assert parse_calls == ["2026-12-10"]
    assert (
        check_site(
            report_path=warm_md,
            output_path=warm,
            template_path=ROOT / "site",
        )
        == []
    )

    cold_files = {
        path.relative_to(cold).as_posix(): path.read_bytes()
        for path in sorted(cold.rglob("*"))
        if path.is_file()
    }
    warm_files = {
        path.relative_to(warm).as_posix(): path.read_bytes()
        for path in sorted(warm.rglob("*"))
        if path.is_file()
    }
    assert cold_files == warm_files

    rendered = (warm / "index.html").read_text(encoding="utf-8")
    archive_rendered = (warm / "reports" / "index.html").read_text(encoding="utf-8")
    for text in (rendered, archive_rendered):
        assert f"shared CVE ({headline_meta_cve})" in text
        assert f"shared CVE ({empty_meta_body_cve})" not in text
        assert f"shared CVE ({other_rollup_body_cve})" not in text
        assert f"shared CVE ({feed_body_cve})" not in text

    cached_payload = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cached_payload["schema_version"] == site_builder.SITE_CACHE_SCHEMA_VERSION
    [entry] = cached_payload["entries"].values()
    cached_sources = {
        row["url"]: row
        for row in entry["artifact"]["source_coverage"]["plan"]["sources"]
    }
    assert (
        "source_cve_limit_exceeded"
        in cached_sources[prior_rollup_empty_meta["link"]]["reason_codes"]
    )
    assert cached_sources[prior_rollup_empty_meta["link"]]["metadata_cves"] == []
    assert (
        "source_cve_limit_exceeded"
        in cached_sources[prior_rollup_with_meta["link"]]["reason_codes"]
    )
    assert cached_sources[prior_rollup_with_meta["link"]]["metadata_cves"] == [
        headline_meta_cve
    ]
    assert (
        "source_content_limit_exceeded"
        in cached_sources[prior_bulk_feed["link"]]["reason_codes"]
    )
    assert cached_sources[prior_bulk_feed["link"]]["metadata_cves"] == []


def test_dotted_brand_anchor_does_not_self_corroborate_without_other_terms():
    src = ConnectionItem.from_fields(
        url="https://example.com/security/glinet-executive-news",
        issue_date=date(2026, 12, 6),
        title="GL.iNet appoints chief financial officer",
        publisher="Example Security",
    )
    tgt = ConnectionItem.from_fields(
        url="https://news.example.org/2026/11/glinet-router-flaw",
        issue_date=date(2026, 11, 23),
        title="Hackers exploit GL.iNet cloud flaw on routers",
        publisher="Example News",
    )

    result = evaluate_connection(src, tgt)

    assert result.connected is False
    assert result.reason == "insufficient_corroboration"


def test_static_artifact_snapshot_registers_reporting_connections_contract():
    assert "contracts/reporting-connections-v1.json" in SNAPSHOT_FILES
    assert "contracts/reporting-connections-v1.json" in REQUIRED_INPUTS
