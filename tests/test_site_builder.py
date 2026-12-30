from __future__ import annotations

import hashlib
import html as _html
import json
import re
import shutil
import subprocess
import sys
import tracemalloc
from datetime import date as _date
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

import scripts.build_site as site_builder
from src.core.report_artifact import parse_report_artifact
from scripts.build_site import (
    ArchiveConflictError,
    archive_previous_report,
    build_site,
    check_site,
)

from test_report_artifact import REPORT

ROOT = Path(__file__).resolve().parents[1]


def report_v2() -> str:
    return (
        REPORT.replace("schema_version: 1", "schema_version: 2")
        .replace(
            "generated_at: 2026-08-13T13:21:22Z",
            "generated_at: 2026-08-13T13:21:22Z\n"
            "digest_issue_url: https://ricomanifesto.github.io/"
            "SentryDigest/archive/2026-08-13/",
        )
        .replace(
            "- **CVE IDs**: CVE-2026-1234, CVE-2026-12345678",
            "- **CVE IDs**: CVE-2026-1234, CVE-2026-12345678\n"
            "- **Reporting**: [Example Security — Critical vendor flaw exploited]"
            "(https://example.com/security/advisory)",
        )
        .replace(
            "- **Action**: investigate",
            "- **Action**: investigate\n"
            "- **Reporting**: [Research Team — Independent follow-up]"
            "(https://research.example.net/follow-up)",
        )
    )


def build_fixture(tmp_path: Path, report: str = REPORT) -> Path:
    report_path = tmp_path / "index.md"
    report_path.write_text(report)
    output_path = tmp_path / "site"
    build_site(
        report_path=report_path,
        output_path=output_path,
        template_path=ROOT / "site",
    )
    return output_path


def test_site_builder_renders_meaningful_initial_html_without_cdn_scripts(tmp_path):
    output_path = build_fixture(tmp_path)
    html = (output_path / "index.html").read_text()

    assert "Attackers are exploiting an exposed service." in html
    assert (
        '<h1 id="exploitation-report">'
        '<time datetime="2026-08-13">August 13, 2026</time></h1>' in html
    )
    assert "report-kicker" not in html
    assert html.count("<h1") == 1
    assert 'datetime="2026-08-13T13:21:22Z"' in html
    assert "Example vulnerability (CVE-2026-1234)" in html
    assert "jsdelivr" not in html.lower()
    assert 'src="assets/vendor/dompurify.min.js?' in html


def test_site_builder_embeds_source_owned_finding_metadata(tmp_path):
    output_path = build_fixture(tmp_path)
    html = (output_path / "index.html").read_text()

    assert 'data-severity="critical"' in html
    assert 'data-exploitation-status="active"' in html
    assert 'data-action="patch"' in html
    assert (
        '<span id="cve-2026-1234" class="cve-handoff-target" aria-hidden="true"></span>'
        in html
    )
    assert (
        '<span id="cve-2026-12345678" class="cve-handoff-target" aria-hidden="true"></span>'
        in html
    )
    assert html.count('data-severity="critical"') == 1


def test_site_builder_emits_one_handoff_target_for_a_cve_shared_by_findings(
    tmp_path,
):
    report = REPORT.replace(
        "- **Action**: investigate\n\n## Affected Systems and Products",
        "- **Action**: investigate\n"
        "- **CVE IDs**: CVE-2026-1234\n\n"
        "## Affected Systems and Products",
    )

    output_path = build_fixture(tmp_path, report)
    html = (output_path / "index.html").read_text()

    assert html.count('id="cve-2026-1234" class="cve-handoff-target"') == 1
    assert html.count('href="https://nvd.nist.gov/vuln/detail/CVE-2026-1234"') == 2


@pytest.mark.parametrize(
    "title", ["CVE-2026-1234", "cve-2026-1234", "CVE-2026-12345678"]
)
@pytest.mark.parametrize("later_finding", [False, True])
def test_cve_only_headings_preserve_unique_handoff_and_navigation_targets(
    tmp_path, title, later_finding
):
    original_title = (
        "Vulnerability without an assigned CVE"
        if later_finding
        else "Example vulnerability (CVE-2026-1234)"
    )
    report = REPORT.replace(f"### {original_title}\n", f"### {title}\n")
    artifact = parse_report_artifact(report)
    finding = artifact.findings[int(later_finding)]
    output_path = build_fixture(tmp_path, report)
    page = (output_path / "index.html").read_text()

    ids = re.findall(r'\bid="([^"]+)"', page)
    assert len(ids) == len(set(ids))
    assert page.count(f'id="{title.lower()}" class="cve-handoff-target"') == 1
    assert finding.slug != title.lower()
    assert page.count(f'id="{finding.slug}"') == 1
    assert page.count(f'class="finding-link" href="#{finding.slug}"') == 2
    assert f'aria-controls="{finding.slug}-details"' in page
    assert page.count(f'id="{finding.slug}-details"') == 1


def test_descriptive_headings_keep_former_cve_only_bookmark_targets(tmp_path):
    output = build_fixture(tmp_path)
    page = (output / "index.html").read_text()
    assert page.count('id="finding-cve-2026-1234"') == 1
    assert page.count('id="finding-cve-2026-12345678"') == 1
    ids = re.findall(r'\bid="([^"]+)"', page)
    assert len(ids) == len(set(ids))


def test_bookmark_alias_cannot_steal_a_section_heading_id(tmp_path):
    report = REPORT + "\n## Finding CVE-2026-1234\n\nSupporting notes.\n"
    output = build_fixture(tmp_path, report)
    page = (output / "index.html").read_text()
    assert page.count('id="finding-cve-2026-1234"') == 1
    assert '<h2 id="finding-cve-2026-1234">' in page


def test_site_builder_renders_each_finding_classification_once_in_initial_html(
    tmp_path,
):
    output_path = build_fixture(tmp_path)
    html = (output_path / "index.html").read_text()

    assert html.count('class="finding-disclosure"') == 2
    assert html.count('class="badge badge-severity"') == 2
    assert html.count('class="badge badge-exploitation-status"') == 2
    assert html.count('class="badge badge-action"') == 2
    assert html.count('class="cve-chip"') == 2
    assert "<strong>Severity</strong>" not in html
    assert "<strong>Exploitation Status</strong>" not in html
    assert "<strong>Action</strong>" not in html
    assert "<strong>CVE IDs</strong>" not in html
    assert ">Critical</span>" in html
    assert ">Exploited in the wild</span>" in html
    assert (
        'title="A source directly confirms attackers are exploiting this CVE."' in html
    )
    assert html.count('class="badge-legend"') == 1
    assert ">Patch</span>" in html
    assert 'target="_blank" rel="noopener noreferrer"' in html


def test_site_builder_renders_computed_report_shape_and_digest_link(tmp_path):
    output_path = build_fixture(tmp_path)
    html = (output_path / "index.html").read_text()

    assert "2 findings · 2 CVEs" in html
    assert 'href="https://sentrydigest.ricomanifesto.com/"' in html


def test_site_builder_publishes_a_minimal_current_finding_manifest(tmp_path):
    output_path = build_fixture(tmp_path)
    manifest = json.loads((output_path / "current-findings.json").read_text())

    assert manifest == {
        "schema_version": 1,
        "report_date": "2026-08-13",
        "generated_at": "2026-08-13T13:21:22Z",
        "report_url": "https://sentryinsight.ricomanifesto.com/",
        "finding_count": 2,
        "complete_cve_count": 2,
        "cve_ids": ["CVE-2026-1234", "CVE-2026-12345678"],
        "markdown_sha256": hashlib.sha256(REPORT.encode("utf-8")).hexdigest(),
    }


def test_site_builder_renders_input_grounded_reporting_and_dated_digest_handoffs(
    tmp_path,
):
    output_path = build_fixture(tmp_path, report_v2())
    html = (output_path / "index.html").read_text()

    assert html.count('class="finding-reporting"') == 2
    assert (
        'class="reporting-source" href="https://example.com/security/advisory" '
        'target="_blank" rel="noopener noreferrer"' in html
    )
    assert (
        'href="https://sentrydigest.ricomanifesto.com/archive/2026-08-13/'
        '#reporting-cc16b55febdc">Digest context</a>' in html
    )
    assert (
        'href="https://sentrydigest.ricomanifesto.com/archive/2026-08-13/">'
        "Sentry Digest issue for this report date</a>" in html
    )
    assert "<strong>Reporting</strong>:" not in html
    metadata = json.loads(
        html.split('<script id="report-metadata" type="application/json">', 1)[1].split(
            "</script>", 1
        )[0]
    )
    assert metadata["digest_issue_url"].endswith("/archive/2026-08-13/")
    assert metadata["findings"][0]["reporting"][0]["publisher"] == "Example Security"


def test_site_builder_sets_theme_before_styles_and_renders_vector_brand_lockup(
    tmp_path,
):
    output_path = build_fixture(tmp_path)
    report_html = (output_path / "index.html").read_text()
    archive_html = (output_path / "reports" / "index.html").read_text()

    for html, icon_src in (
        (report_html, "assets/icon.svg"),
        (archive_html, "../assets/icon.svg"),
    ):
        head = html.split("</head>", maxsplit=1)[0]
        assert '<html lang="en" data-theme="light">' in head
        assert '<meta name="theme-color" content="#f4f7f9">' in head
        assert head.index('meta name="theme-color"') < head.index(
            "prefers-color-scheme: dark"
        )
        assert head.index("prefers-color-scheme: dark") < head.index(
            "sentryinsight-theme"
        )
        assert head.index("sentryinsight-theme") < head.index("<style>")
        assert "#10171d" in head
        assert 'aria-label="SentryInsight latest report"' in html
        assert (
            f'<img class="brand-mark" src="{icon_src}" alt="" width="28" height="28">'
            in html
        )
        assert '<span class="brand-wordmark">SentryInsight</span>' in html
        assert "brand-logo" not in html
        assert "logo-lockup-light.png" not in html
        assert "logo-lockup-dark.png" not in html

    assert "report-kicker" not in report_html
    assert 'class="eyebrow"' not in archive_html


def test_entry_pages_carry_their_styles_and_dated_pages_share_the_file(tmp_path):
    archived = report_v2().replace("2026-08-13", "2026-08-12")
    output_path = build_history(tmp_path, report_v2(), {"2026-08-12": archived})
    css = (ROOT / "site" / "site.css").read_text()

    for name in ("index.html", "reports/index.html"):
        page = (output_path / name).read_text()
        assert page.count(f"<style>{css}</style>") == 1
        assert 'rel="stylesheet"' not in page

    dated = (output_path / "reports" / "2026-08-12.html").read_text()
    assert dated.count('<link rel="stylesheet" href="../assets/site.css?v=') == 1
    assert "<style>" not in dated


@pytest.mark.parametrize(
    ("page", "css"),
    [
        ("<head></head>", "body{}"),
        ('<link rel="stylesheet" href="a.css">' * 2, "body{}"),
        ('<link rel="stylesheet" href="a.css">', "body{}</STYLE><script>"),
    ],
)
def test_inlining_refuses_an_unexpected_page_or_unsafe_styles(page, css):
    with pytest.raises(site_builder.SiteBuildError, match="stylesheet"):
        site_builder._inline_stylesheet(page, css=css, href="a.css")


def test_site_builder_generates_clean_desktop_and_mobile_section_maps(tmp_path):
    output_path = build_fixture(tmp_path)
    html = (output_path / "index.html").read_text()

    # Desktop TOC, mobile TOC, triage summary table, and finding heading anchor.
    assert html.count('href="#example-vulnerability-cve-2026-1234"') == 4
    assert 'aria-label="Report sections"' in html
    assert "<summary>On this page</summary>" in html
    # The CVE suffix repeats the linked CVE chip, so labels drop it.
    toc_label = "Example vulnerability"
    assert f">{toc_label}</a>" in html
    assert f">{toc_label} Critical" not in html


def test_site_builder_generates_truthful_archive_manifest_and_pages(tmp_path):
    output_path = build_fixture(tmp_path)
    manifest = json.loads((output_path / "reports" / "index.json").read_text())
    archive_html = (output_path / "reports" / "index.html").read_text()

    assert manifest["schema_version"] == 1
    assert manifest["reports"] == []
    assert "No archived reports yet" in archive_html
    assert (
        "Reports accumulate through daily rollovers. Retained history begins with the "
        "Thursday, August 13, 2026 report at the first date change." in archive_html
    )


def test_previous_report_rolls_into_immutable_history_when_date_advances(tmp_path):
    reports_path = tmp_path / "site" / "reports"
    reports_path.mkdir(parents=True)
    next_report = parse_report_artifact(REPORT.replace("2026-08-13", "2026-08-14"))

    archive_previous_report(
        current_source=REPORT,
        next_report=next_report,
        reports_path=reports_path,
    )

    archived_report = reports_path / "2026-08-13.md"
    assert archived_report.read_text() == REPORT

    current_report = tmp_path / "index.md"
    current_report.write_text(next_report.source)
    build_site(
        report_path=current_report,
        output_path=tmp_path / "site",
        template_path=ROOT / "site",
    )
    manifest = json.loads((reports_path / "index.json").read_text())
    assert manifest["reports"] == [
        {
            "report_date": "2026-08-13",
            "generated_at": "2026-08-13T13:21:22Z",
            "html_path": "2026-08-13.html",
            "markdown_path": "2026-08-13.md",
            "finding_count": 2,
            "cve_count": 2,
            "markdown_sha256": hashlib.sha256(REPORT.encode("utf-8")).hexdigest(),
        }
    ]
    assert (
        "Reports accumulate through daily rollovers. Retained history begins "
        "Thursday, August 13, 2026." in (reports_path / "index.html").read_text()
    )
    current_html = (tmp_path / "site" / "index.html").read_text()
    archived_html = (reports_path / "2026-08-13.html").read_text()
    # The hidden text holds the line's place until the script writes the real age.
    assert (
        '<span id="report-age"><span aria-hidden="true" style="visibility:hidden">'
        " · updated 00h ago</span></span>" in current_html
    )
    assert "Archived snapshot" not in current_html
    assert 'id="report-age"' not in archived_html
    assert '<span class="report-frozen"> · Archived snapshot</span>' in archived_html


def test_second_rollover_accumulates_ordered_history_and_pluralizes(tmp_path):
    output_path = tmp_path / "site"
    reports_path = output_path / "reports"
    reports_path.mkdir(parents=True)
    second_source = REPORT.replace("2026-08-13", "2026-08-14")
    third_source = REPORT.replace("2026-08-13", "2026-08-15")

    archive_previous_report(
        current_source=REPORT,
        next_report=parse_report_artifact(second_source),
        reports_path=reports_path,
    )
    first_bytes = (reports_path / "2026-08-13.md").read_bytes()
    archive_previous_report(
        current_source=second_source,
        next_report=parse_report_artifact(third_source),
        reports_path=reports_path,
    )
    current_report = tmp_path / "index.md"
    current_report.write_text(third_source)
    build_site(
        report_path=current_report,
        output_path=output_path,
        template_path=ROOT / "site",
    )

    assert (reports_path / "2026-08-13.md").read_bytes() == first_bytes
    assert (reports_path / "2026-08-14.md").read_text() == second_source
    manifest = json.loads((reports_path / "index.json").read_text())
    assert [entry["report_date"] for entry in manifest["reports"]] == [
        "2026-08-14",
        "2026-08-13",
    ]
    archive_html = (reports_path / "index.html").read_text()
    assert "2 reports available" in archive_html
    assert "1 report available" not in archive_html
    assert archive_html.index("2026-08-14.html") < archive_html.index("2026-08-13.html")
    assert "Retained history begins Thursday, August 13, 2026." in archive_html
    for report_date in ("2026-08-13", "2026-08-14"):
        dated_html = (reports_path / f"{report_date}.html").read_text()
        assert 'id="report-age"' not in dated_html
        assert "Archived snapshot" in dated_html

    namespace = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    sitemap = ET.parse(output_path / "sitemap.xml")
    locations = [node.text for node in sitemap.findall("s:url/s:loc", namespace)]
    assert locations == [
        "https://sentryinsight.ricomanifesto.com/",
        "https://sentryinsight.ricomanifesto.com/reports/",
        "https://sentryinsight.ricomanifesto.com/reports/2026-08-14.html",
        "https://sentryinsight.ricomanifesto.com/reports/2026-08-13.html",
    ]


def test_same_day_refresh_does_not_archive_or_conflict(tmp_path):
    reports_path = tmp_path / "reports"
    next_report = parse_report_artifact(
        REPORT.replace("exposed service", "edge appliance")
    )

    archive_previous_report(
        current_source=REPORT,
        next_report=next_report,
        reports_path=reports_path,
    )

    assert not reports_path.exists()


def test_site_builder_refuses_to_overwrite_different_content_for_same_date(tmp_path):
    reports_path = tmp_path / "reports"
    reports_path.mkdir()
    (reports_path / "2026-08-13.md").write_text("other content")
    next_report = parse_report_artifact(REPORT.replace("2026-08-13", "2026-08-14"))

    with pytest.raises(ArchiveConflictError, match="2026-08-13"):
        archive_previous_report(
            current_source=REPORT,
            next_report=next_report,
            reports_path=reports_path,
        )


def test_site_builder_disables_raw_html_and_active_link_protocols(tmp_path):
    malicious = REPORT.replace(
        "Attackers are exploiting an exposed service.",
        '<img src=x onerror="alert(1)"> '
        "<script>alert(1)</script> "
        "[unsafe](javascript:alert(1))",
    )
    output_path = build_fixture(tmp_path, malicious)
    html = (output_path / "index.html").read_text()

    assert "<script>alert(1)</script>" not in html
    assert "<img src=x" not in html
    assert 'href="javascript:' not in html
    assert "onerror=" not in html


def test_site_check_detects_generated_output_drift(tmp_path):
    output_path = build_fixture(tmp_path)

    assert (
        check_site(
            report_path=tmp_path / "index.md",
            output_path=output_path,
            template_path=ROOT / "site",
        )
        == []
    )

    (output_path / "index.html").write_text("stale viewer")

    assert check_site(
        report_path=tmp_path / "index.md",
        output_path=output_path,
        template_path=ROOT / "site",
    ) == ["index.html"]


def test_vendor_advisory_remains_a_link_instead_of_an_embedded_nvd_cve(tmp_path):
    source = REPORT.replace(
        "- **CVE IDs**:",
        "- **Vendor Links**: https://vendor.example/security/CVE-2026-1234\n- **CVE IDs**:",
        1,
    )
    html = (build_fixture(tmp_path, source) / "index.html").read_text()
    assert 'href="https://vendor.example/security/CVE-2026-1234"' in html


def test_prose_links_only_complete_cve_identifiers():
    from markdown_it import MarkdownIt

    from src.core.report_rendering import _link_cves

    markdown = MarkdownIt("commonmark")
    tokens = markdown.parse(
        "(cVe-2026-1234), CVE-2026-123456789. XCVE-2026-1234 CVE-2026-5678X"
    )
    _link_cves(tokens)
    rendered = markdown.renderer.render(tokens, markdown.options, {})
    assert re.findall(
        r'href="https://nvd\.nist\.gov/vuln/detail/([^"]+)"', rendered
    ) == [
        "CVE-2026-1234",
        "CVE-2026-123456789",
    ]
    assert "XCVE-2026-1234 CVE-2026-5678X" in rendered


def test_titles_drop_only_a_cve_suffix_that_repeats_the_chips():
    from scripts.build_site import _display_title

    class F:
        def __init__(self, title, cves):
            self.title, self.cve_ids = title, tuple(cves)

    a, b = "CVE-2026-1234", "CVE-2026-5678"
    assert _display_title(F(f"Gateway RCE — {a}", [a])) == "Gateway RCE"
    assert _display_title(F(f"Gateway RCE ({a})", [a])) == "Gateway RCE"
    assert _display_title(F(f"Gateway — {a}, {b}", [a, b])) == "Gateway"
    # A suffix naming a CVE the finding does not carry stays visible.
    assert _display_title(F(f"Gateway — {b}", [a])) == f"Gateway — {b}"
    assert _display_title(F("Gateway RCE", [a])) == "Gateway RCE"
    assert _display_title(F(a, [a])) == a


def test_single_asterisks_stay_literal_while_bold_labels_render():
    from markdown_it import MarkdownIt

    from src.core.report_rendering import _literal_single_asterisks

    markdown = MarkdownIt("commonmark")
    tokens = markdown.parse(
        '- **Description**: "*sshole" accounts with hash "*" in /etc/shadow'
    )
    _literal_single_asterisks(tokens)
    rendered = markdown.renderer.render(tokens, markdown.options, {})
    assert "<strong>Description</strong>" in rendered
    assert "<em>" not in rendered
    assert "&quot;*sshole&quot; accounts with hash &quot;*&quot; in" in rendered


def test_vendor_links_are_labelled_by_host():
    from src.core.report_rendering import _vendor_link_labels

    assert _vendor_link_labels(
        [
            "https://www.zyxel.com/advisory-1",
            "https://nvd.nist.gov/vuln/detail/CVE-2026-1234",
            "https://www.zyxel.com/advisory-2",
        ]
    ) == ["zyxel.com", "nvd.nist.gov", "zyxel.com (2)"]


# CVE reporting history: computed from the retained archive for the current
# report only. Dated pages never change.


def history_report(report_date: str, findings, schema: int = 2) -> str:
    """A minimal valid report; findings are (title, cves, labels, sources)."""
    blocks = []
    for title, cves, labels, sources in findings:
        severity, status, action = labels
        lines = [
            f"### {title}",
            "- **Description**: A described vulnerability.",
            f"- **Severity**: {severity}",
            f"- **Exploitation Status**: {status}",
            f"- **Action**: {action}",
        ]
        if cves:
            lines.append(f"- **CVE IDs**: {', '.join(cves)}")
        if schema >= 2:
            lines.append(
                "- **Reporting**: "
                + ", ".join(
                    f"[{publisher} — {headline}]({url})"
                    for publisher, headline, url in sources
                )
            )
        blocks.append("\n".join(lines))
    header = f"---\nschema_version: {schema}\nreport_date: {report_date}\ngenerated_at: {report_date}T12:00:00Z\n"
    if schema >= 2:
        header += f"digest_issue_url: https://ricomanifesto.github.io/SentryDigest/archive/{report_date}/\n"
    return (
        header
        + "---\n# Exploitation Report\n\n## Executive Summary\n\nSummary.\n\n"
        + "## Active Exploitation Details\n\n"
        + "\n\n".join(blocks)
        + "\n"
    )


SRC_A = ("Example News", "Flaw exploited", "https://news.example.com/a")
SRC_B = ("Other Desk", "CISA warns", "https://desk.example.org/b")
HIGH_POTENTIAL = ("high", "potential", "patch")
HIGH_UNKNOWN = ("high", "unknown", "patch")


def build_history(tmp_path: Path, current: str, archived: dict[str, str]) -> Path:
    output = tmp_path / "site"
    reports = output / "reports"
    reports.mkdir(parents=True)
    for day, text in archived.items():
        (reports / f"{day}.md").write_text(text)
    (tmp_path / "index.md").write_text(current)
    build_site(
        report_path=tmp_path / "index.md",
        output_path=output,
        template_path=ROOT / "site",
    )
    return output


def without_styles(page: str) -> str:
    """The page minus its inlined stylesheet, whose rules name every class."""
    styles = f"<style>{(ROOT / 'site' / 'site.css').read_text()}</style>"
    assert page.count(styles) == 1
    return page.replace(styles, "")


def history_notes(page: str) -> str:
    match = re.findall(r'<div class="finding-history".*?</div>', page, re.S)
    return "\n".join(match)


def text_of(fragment: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", "", fragment))


def test_history_counts_earlier_report_dates_and_links_each_in_date_order(tmp_path):
    finding = ("Flaw (CVE-2026-1111)", ["CVE-2026-1111"], HIGH_POTENTIAL, [SRC_A])
    archived = {
        d: history_report(d, [finding])
        for d in ("2026-08-14", "2026-08-15", "2026-08-17")
    }
    site = build_history(tmp_path, history_report("2026-08-18", [finding]), archived)
    notes = history_notes((site / "index.html").read_text())
    assert "Reported on 3 earlier report dates since August 14" in text_of(notes)
    links = re.findall(r'href="(reports/[^"]+)"', notes)
    assert links == [
        f"reports/{d}.html#cve-2026-1111"
        for d in ("2026-08-14", "2026-08-15", "2026-08-17")
    ]


def test_a_cve_listed_twice_in_one_report_is_one_observation_on_its_first_finding(
    tmp_path,
):
    first = ("First flaw", ["CVE-2026-2222"], HIGH_POTENTIAL, [SRC_A])
    second = ("Second flaw", ["CVE-2026-2222"], HIGH_UNKNOWN, [SRC_B])
    site = build_history(
        tmp_path,
        history_report("2026-08-20", [first]),
        {"2026-08-19": history_report("2026-08-19", [first, second])},
    )
    notes = text_of(history_notes((site / "index.html").read_text()))
    assert "Reported on 1 earlier report date since August 19" in notes
    archived_page = (site / "reports" / "2026-08-19.html").read_text()
    anchor = archived_page.index('id="cve-2026-2222"')
    assert (
        archived_page.index('id="first-flaw"')
        < anchor
        < archived_page.index('id="second-flaw"')
    )
    assert archived_page.count('id="cve-2026-2222"') == 1
    # The earlier observation is the first finding, so its sources are compared.
    assert "This finding and the August 19 finding cite the same source." in notes


def test_classification_names_the_previous_retained_report_even_days_back(tmp_path):
    keep = ("Kept", ["CVE-2026-3001"], HIGH_POTENTIAL, [SRC_A])
    older = ("Older", ["CVE-2026-3002"], HIGH_POTENTIAL, [SRC_A])
    fresh = ("Fresh", ["CVE-2026-3003"], HIGH_POTENTIAL, [SRC_A])
    archived = {
        "2026-08-10": history_report("2026-08-10", [older]),
        "2026-08-14": history_report("2026-08-14", [keep]),
    }
    site = build_history(
        tmp_path, history_report("2026-08-21", [keep, older, fresh]), archived
    )
    page = (site / "index.html").read_text()
    summary = text_of(
        re.search(r'<p id="cve-history-summary".*?</p>', page, re.S).group(0)
    )
    assert summary == (
        "Compared with the retained archive: 1 CVE is new to it, 1 was also in the "
        "August 14 report, and 1 was last reported earlier. CVE reporting history"
    )
    assert 'href="reports/#cve-history"' in page
    notes = text_of(history_notes(page))
    assert "CVE-2026-3003. First report of this CVE in the retained archive." in notes


def test_an_earlier_report_format_gives_dates_and_links_but_no_label_comparison(
    tmp_path,
):
    finding = (
        "Flaw (CVE-2026-4444)",
        ["CVE-2026-4444"],
        ("critical", "active", "patch"),
        [SRC_A],
    )
    site = build_history(
        tmp_path,
        history_report("2026-08-20", [finding]),
        {"2026-08-13": history_report("2026-08-13", [finding], schema=1)},
    )
    notes = history_notes((site / "index.html").read_text())
    text = text_of(notes)
    assert (
        "That report used an earlier report format, so its labels are not compared."
        in text
    )
    assert 'href="reports/2026-08-13.html#cve-2026-4444"' in notes
    for label in ("labelled", "Critical", "Exploited", "cite"):
        assert label not in text


def test_same_format_names_sources_and_quotes_dated_labels(tmp_path):
    before = ("Flaw (CVE-2026-5555)", ["CVE-2026-5555"], HIGH_POTENTIAL, [SRC_A])
    same_sources = ("Flaw (CVE-2026-5555)", ["CVE-2026-5555"], HIGH_UNKNOWN, [SRC_A])
    site = build_history(
        tmp_path,
        history_report("2026-08-20", [same_sources]),
        {"2026-08-19": history_report("2026-08-19", [before])},
    )
    text = text_of(history_notes((site / "index.html").read_text()))
    assert (
        "The August 19 finding was labelled High · Exploitable, no attacks seen · Patch."
        in text
    )
    assert "This finding and the August 19 finding cite the same source." in text
    assert "cites a source" not in text

    new_source = (
        "Flaw (CVE-2026-5555)",
        ["CVE-2026-5555"],
        HIGH_POTENTIAL,
        [SRC_A, SRC_B],
    )
    site = build_history(
        tmp_path / "b",
        history_report("2026-08-20", [new_source]),
        {"2026-08-19": history_report("2026-08-19", [before])},
    )
    notes = history_notes((site / "index.html").read_text())
    text = text_of(notes)
    assert (
        "This finding cites a source the August 19 finding did not: Other Desk — CISA warns."
        in text
    )
    assert 'href="https://desk.example.org/b"' in notes
    assert "The August 19 finding had the same labels." in text
    for banned in (
        "changed",
        "rose",
        "fell",
        "escalat",
        "downgrad",
        " now ",
        "no longer",
        "confirmed",
        "first seen",
        "times",
        " days",
    ):
        assert banned not in text.lower(), banned


def test_no_archive_and_no_cve_findings_render_no_history_markup(tmp_path):
    no_cve = ("Unnumbered flaw", [], HIGH_POTENTIAL, [SRC_A])
    site = build_history(tmp_path, history_report("2026-08-20", [no_cve]), {})
    page = without_styles((site / "index.html").read_text())
    assert "cve-history" not in page and "finding-history" not in page
    assert 'id="cve-history"' not in (site / "reports" / "index.html").read_text()

    site = build_history(
        tmp_path / "b",
        history_report("2026-08-20", [no_cve]),
        {"2026-08-19": history_report("2026-08-19", [no_cve])},
    )
    page = without_styles((site / "index.html").read_text())
    assert "cve-history-summary" not in page and "finding-history" not in page
    archive = (site / "reports" / "index.html").read_text()
    assert (
        "<ol" not in archive.split('id="cve-history"')[1].split("</section>")[0]
    ), "no empty list"


def test_history_text_is_escaped_and_links_are_http_or_relative(tmp_path):
    # The report parser already refuses tags in reporting labels; these are
    # the characters it accepts that still need escaping.
    hostile = (
        'Pub & "Co" <x',
        '5 < 6 & "quoted" > 4',
        "https://news.example.com/x?a=1&b='2'",
    )
    before = ("Flaw (CVE-2026-6666)", ["CVE-2026-6666"], HIGH_POTENTIAL, [SRC_A])
    after = (
        "Flaw (CVE-2026-6666)",
        ["CVE-2026-6666"],
        HIGH_POTENTIAL,
        [SRC_A, hostile],
    )
    site = build_history(
        tmp_path,
        history_report("2026-08-20", [after]),
        {"2026-08-19": history_report("2026-08-19", [before])},
    )
    notes = history_notes((site / "index.html").read_text())
    assert "Pub &amp; &quot;Co&quot; &lt;x" in notes
    assert "5 &lt; 6 &amp; &quot;quoted&quot; &gt; 4" in notes
    assert 'href="https://news.example.com/x?a=1&amp;b=&#x27;2&#x27;"' in notes
    for href in re.findall(r'href="([^"]*)"', notes):
        assert href.startswith(("https://", "http://", "reports/")), href


def assert_history_links_resolve(site: Path) -> int:
    checked = 0
    pages = {
        site / "index.html": history_notes((site / "index.html").read_text())
        + (
            re.search(
                r'<p id="cve-history-summary".*?</p>',
                (site / "index.html").read_text(),
                re.S,
            )
            or [""]
        )[0],
        site
        / "reports"
        / "index.html": (site / "reports" / "index.html")
        .read_text()
        .split('id="cve-history"', 1)[-1],
    }
    for page, fragment in pages.items():
        for href in re.findall(r'href="([^"#]*\.html|[^"#]*/)?#([^"]+)"', fragment):
            target_path, anchor = href
            target = (page.parent / target_path) if target_path else page
            if target.is_dir():
                target = target / "index.html"
            assert f'id="{anchor}"' in target.read_text(), (page.name, href)
            checked += 1
    return checked


def test_a_failing_projection_publishes_the_report_without_history(
    tmp_path, monkeypatch, capsys
):
    finding = ("Flaw (CVE-2026-8888)", ["CVE-2026-8888"], HIGH_POTENTIAL, [SRC_A])
    archived = {"2026-08-19": history_report("2026-08-19", [finding])}
    monkeypatch.setattr(site_builder, "_history_view", lambda *a: None)
    plain = build_history(
        tmp_path / "plain", history_report("2026-08-20", [finding]), archived
    )

    def broken(*args):
        raise RuntimeError("history projection failure")

    monkeypatch.setattr(site_builder, "_history_view", broken)
    capsys.readouterr()
    failed = build_history(
        tmp_path / "failed", history_report("2026-08-20", [finding]), archived
    )
    warning = capsys.readouterr().err
    assert warning.count("\n") == 1 and "CVE reporting history omitted" in warning
    for name in ("index.html", "reports/index.html", "reports/2026-08-19.html"):
        assert (failed / name).read_bytes() == (plain / name).read_bytes(), name
    assert "finding-history" not in (failed / "index.html").read_text()


@pytest.mark.parametrize(
    "days, gaps",
    [
        (["2026-08-10", "2026-08-12", "2026-08-13"], "(Aug 11)"),
        (["2026-08-10", "2026-08-11", "2026-08-14"], "(Aug 12–Aug 13)"),
        (["2026-08-10", "2026-08-11", "2026-08-12"], None),
    ],
)
def test_coverage_names_gap_ranges_exactly_at_the_edges(tmp_path, days, gaps):
    finding = ("Flaw (CVE-2026-9999)", ["CVE-2026-9999"], HIGH_POTENTIAL, [SRC_A])
    *older, current = days
    site = build_history(
        tmp_path,
        history_report(current, [finding]),
        {d: history_report(d, [finding]) for d in older},
    )
    archive = text_of(
        (site / "reports" / "index.html")
        .read_text()
        .split('id="cve-history"', 1)[1]
        .split("</section>")[0]
    )
    assert (
        f"This archive holds 3 report dates from August 10 to August {current[-2:].lstrip('0')}, 2026, one report per date."
        in archive
    )
    if gaps is None:
        assert "It has a report for every date in that span." in archive
    else:
        missing = 1 if "–" not in gaps else 2
        assert (
            f"It has no report for {missing} date{'s' if missing > 1 else ''} in that span {gaps}"
            in archive
        )


def real_archive_copy(tmp_path: Path) -> Path:
    site = tmp_path / "real"
    shutil.copytree(ROOT / "reports", site / "reports")
    for relative in ("index.html", "assets/site.css", "assets/report.js"):
        (site / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, site / relative)
    return site


def test_real_archive_history_matches_a_recount_from_parsed_artifacts(tmp_path):
    site = real_archive_copy(tmp_path)
    build_site(
        report_path=ROOT / "index.md", output_path=site, template_path=ROOT / "site"
    )
    current = parse_report_artifact((ROOT / "index.md").read_text())
    archived = [
        parse_report_artifact(p.read_text())
        for p in sorted((ROOT / "reports").glob("????-??-??.md"))
    ]
    earlier_by_cve: dict[str, set[_date]] = {}
    for artifact in archived:
        for finding in artifact.findings:
            for cve in finding.cve_ids:
                earlier_by_cve.setdefault(cve, set()).add(artifact.report_date)
    previous = max(a.report_date for a in archived)
    current_cves = list(dict.fromkeys(c for f in current.findings for c in f.cve_ids))
    new = sum(1 for c in current_cves if c not in earlier_by_cve)
    also = sum(1 for c in current_cves if previous in earlier_by_cve.get(c, ()))
    earlier = len(current_cves) - new - also
    page = (site / "index.html").read_text()
    if current_cves:
        match = re.search(r'<p id="cve-history-summary".*?</p>', page, re.S)
        assert match is not None
        summary = text_of(match.group(0))
        assert summary.startswith("Compared with the retained archive:")
        numbers = [
            int(n) for n in re.findall(r"(\d+) (?:CVEs? )?(?:is|are|was|were)", summary)
        ]
        assert numbers == [n for n in (new, also, earlier) if n], summary
    else:
        assert 'id="cve-history-summary"' not in page
    all_dates = {a.report_date for a in archived} | {current.report_date}
    by_cve = {c: set(d) for c, d in earlier_by_cve.items()}
    for finding in current.findings:
        for cve in finding.cve_ids:
            by_cve.setdefault(cve, set()).add(current.report_date)
    repeated = sum(1 for dates in by_cve.values() if len(dates) >= 2)
    archive = text_of(
        (site / "reports" / "index.html")
        .read_text()
        .split('id="cve-history"', 1)[1]
        .split("</section>")[0]
    )
    assert f"This archive holds {len(all_dates)} report dates" in archive
    total = sum(len(a.findings) for a in [*archived, current])
    with_cve = sum(1 for a in [*archived, current] for f in a.findings if f.cve_ids)
    assert (
        f"{with_cve} of {total} findings name a CVE; the other {total - with_cve} are not compared."
        in archive
    )
    assert f"{repeated} CVEs appear on more than one report date" in archive
    assert (
        len(
            re.findall(
                r'<li id="history-cve-', (site / "reports" / "index.html").read_text()
            )
        )
        == repeated
    )
    assert assert_history_links_resolve(site) > repeated


def test_every_current_finding_listing_a_cve_gets_its_own_note_counted_once(tmp_path):
    earlier = ("Flaw (CVE-2026-2323)", ["CVE-2026-2323"], HIGH_POTENTIAL, [SRC_A])
    first = ("First flaw", ["CVE-2026-2323"], HIGH_POTENTIAL, [SRC_A])
    second = ("Second flaw", ["CVE-2026-2323"], HIGH_UNKNOWN, [SRC_B])
    site = build_history(
        tmp_path,
        history_report("2026-08-20", [first, second]),
        {"2026-08-19": history_report("2026-08-19", [earlier])},
    )
    page = (site / "index.html").read_text()
    asides = re.findall(r'<div class="finding-history".*?</div>', page, re.S)
    assert len(asides) == 2, "one note in each finding"
    one, two = (text_of(a) for a in asides)
    for aside, note in zip(asides, (one, two)):
        assert "Reported on 1 earlier report date since August 19" in note
        assert 'href="reports/2026-08-19.html#cve-2026-2323"' in aside
    # Each note compares its own finding.
    assert "This finding and the August 19 finding cite the same source." in one
    assert "had the same labels" in one and "lists it first" not in one
    assert (
        "This finding cites a source the August 19 finding did not: Other Desk — CISA warns."
        in two
    )
    assert (
        "The August 19 finding was labelled High · Exploitable, no attacks seen · Patch."
        in two
    )
    assert "This report lists it first under First flaw." in two
    assert 'href="#first-flaw"' in asides[1]
    # One anchor, one count.
    assert page.count('id="cve-2026-2323"') == 1
    summary = text_of(
        re.search(r'<p id="cve-history-summary".*?</p>', page, re.S).group(0)
    )
    assert summary.startswith(
        "Compared with the retained archive: 1 CVE was also in the August 19 report."
    )
    assert_history_links_resolve(site)


def test_sources_are_compared_with_the_first_earlier_finding_not_the_whole_report(
    tmp_path,
):
    # The earlier report lists the CVE in two findings with different sources.
    # Its observation is the first one, so a source only the second cited is
    # still new relative to the compared finding, and the note says so.
    first = ("Flaw (CVE-2026-3434)", ["CVE-2026-3434"], HIGH_POTENTIAL, [SRC_A])
    second = ("Follow-up (CVE-2026-3434)", ["CVE-2026-3434"], HIGH_POTENTIAL, [SRC_B])
    current = ("Flaw (CVE-2026-3434)", ["CVE-2026-3434"], HIGH_POTENTIAL, [SRC_B])
    site = build_history(
        tmp_path,
        history_report("2026-08-20", [current]),
        {"2026-08-19": history_report("2026-08-19", [first, second])},
    )
    notes = history_notes((site / "index.html").read_text())
    text = text_of(notes)
    assert (
        "This finding cites a source the August 19 finding did not: Other Desk — CISA warns."
        in text
    )
    assert "report did not" not in text and "Reported on 1 earlier report date" in text
    assert notes.count('href="reports/2026-08-19.html#cve-2026-3434"') == 1


# Summary first: the report opens on its own first section; the method
# statement and page-level notices sit, verbatim, in a closing "About this
# report" section.

METHOD_HTML = (
    '<aside class="report-method" aria-label="How this report is made">\n'
    "    <strong>AI-assisted defensive triage.</strong>\n"
    "    <span>Built from cybersecurity reporting retained in the "
    '<a href="{url}">Sentry Digest issue for this report date</a>. '
    "Verify NVD and vendor guidance before action.</span>\n"
    "  </aside>"
)


def main_content(page: str) -> str:
    return page.split('<main id="report-content"', 1)[1].split("</main>", 1)[0]


def about_section(page: str) -> str:
    match = re.search(r'<section class="about-report".*?</section>', page, re.S)
    assert match, "About this report section"
    return match.group(0)


def assert_opens_on_first_section(page: str, first_heading_id: str) -> None:
    after_title = main_content(page).split("</h1>", 1)[1]
    assert after_title.startswith(f'<h2 id="{first_heading_id}"'), after_title[:120]
    before = page.split("<body", 1)[1].split(f'<h2 id="{first_heading_id}"', 1)[0]
    for moved in (
        'class="report-method"',
        'role="note"',
        "cve-history-summary",
        "input sources are cited",
    ):
        assert moved not in before, moved


def toc_targets(page: str, label: str) -> list[str]:
    nav = page.split(f'<nav aria-label="{label}">', 1)[1].split("</nav>", 1)[0]
    return re.findall(r'href="#([^"]+)"', nav)


def test_a_report_opens_on_its_summary_and_closes_with_about_this_report(tmp_path):
    site = build_fixture(tmp_path, report_v2())
    page = (site / "index.html").read_text()
    assert_opens_on_first_section(page, "executive-summary")
    about = about_section(page)
    assert (
        about.count('class="report-method"') == 1
        and page.count('class="report-method"') == 1
    )
    assert (
        METHOD_HTML.format(
            url="https://sentrydigest.ricomanifesto.com/archive/2026-08-13/"
        )
        in about
    )
    assert '<h2 id="about-this-report">About this report</h2>' in about
    # Schema 2: About is the last section, after the report's own last one.
    assert main_content(page).rstrip().endswith("</section>")
    assert main_content(page).index("threat-actor-activities") < main_content(
        page
    ).index("about-this-report")
    # The metadata line links to it; both section lists end with it.
    meta = page.split('<div class="report-date"', 1)[1].split("</div>", 1)[0]
    assert (
        '<a class="report-about" href="#about-this-report">AI-assisted · About this report</a>'
        in meta
    )
    for label in ("Report sections",):
        assert page.count(f'<nav aria-label="{label}">') == 2
    desktop = page.split('class="desktop-toc"', 1)[1]
    assert toc_targets(desktop, "Report sections")[-1] == "about-this-report"
    mobile = page.split('class="mobile-toc"', 1)[1]
    assert toc_targets(mobile, "Report sections")[-1] == "about-this-report"
    for target in set(toc_targets(desktop, "Report sections")):
        assert page.count(f'id="{target}"') == 1, target


def test_schema_five_moves_each_notice_once_in_order_before_source_coverage(tmp_path):
    from src.core.source_coverage import coverage_markdown, coverage_notice_html
    from test_source_coverage import fixture

    _, coverage, body, header = fixture()
    site = build_fixture(
        tmp_path, header + body.rstrip() + "\n\n" + coverage_markdown(coverage)
    )
    page = (site / "index.html").read_text()
    assert_opens_on_first_section(page, "executive-summary")
    about = about_section(page)
    notice = coverage_notice_html(coverage)
    assert page.count(notice) == 1 and notice in about, "coverage notice verbatim, once"
    assert about.index('class="report-method"') < about.index(notice)
    content = main_content(page)
    assert content.index("about-this-report") < content.index(
        'id="source-coverage-and-review"'
    )
    targets = toc_targets(page.split('class="desktop-toc"', 1)[1], "Report sections")
    assert targets[-2:] == ["about-this-report", "source-coverage-and-review"]


def test_current_report_moves_the_archive_comparison_after_the_method(tmp_path):
    finding = ("Flaw (CVE-2026-4545)", ["CVE-2026-4545"], HIGH_POTENTIAL, [SRC_A])
    site = build_history(
        tmp_path,
        history_report("2026-08-20", [finding]),
        {"2026-08-19": history_report("2026-08-19", [finding])},
    )
    page = (site / "index.html").read_text()
    assert_opens_on_first_section(page, "executive-summary")
    about = about_section(page)
    summary = re.search(r'<p id="cve-history-summary".*?</p>', page, re.S).group(0)
    assert page.count('id="cve-history-summary"') == 1 and summary in about
    assert about.index('class="report-method"') < about.index(summary)
    archived = (site / "reports" / "2026-08-19.html").read_text()
    assert "cve-history-summary" not in archived and about_section(archived)


def test_a_report_without_a_summary_leads_with_its_own_first_section(tmp_path):
    report = report_v2().replace(
        "## Executive Summary\n\nAttackers are exploiting an exposed service.\n\n", ""
    )
    assert "Executive Summary" not in report
    site = build_fixture(tmp_path, report)
    page = without_styles((site / "index.html").read_text())
    assert_opens_on_first_section(page, "active-exploitation-details")
    assert "executive-summary" not in page and about_section(page)


def test_a_heading_named_about_this_report_keeps_ids_distinct(tmp_path):
    report = report_v2() + "\n## About This Report\n\nAuthor-supplied context.\n"
    site = build_fixture(tmp_path, report)
    page = (site / "index.html").read_text()
    assert (
        page.count('id="about-this-report"') == 1
    ), "the report's own heading keeps its ID"
    about = about_section(page)
    section_id = re.search(r'<h2 id="([^"]+)">About this report</h2>', about).group(1)
    assert section_id != "about-this-report" and page.count(f'id="{section_id}"') == 1
    assert f'<a class="report-about" href="#{section_id}">' in page
    targets = toc_targets(page.split('class="desktop-toc"', 1)[1], "Report sections")
    assert targets[-2:] == ["about-this-report", section_id]


def test_real_archive_pages_open_on_their_first_section_and_keep_notices(tmp_path):
    from src.core.source_coverage import coverage_notice_html

    site = real_archive_copy(tmp_path)
    build_site(
        report_path=ROOT / "index.md", output_path=site, template_path=ROOT / "site"
    )
    pages = {
        site / "index.html": parse_report_artifact((ROOT / "index.md").read_text())
    }
    for path in sorted((site / "reports").glob("????-??-??.html")):
        pages[path] = parse_report_artifact(path.with_suffix(".md").read_text())
    schema_five = 0
    for path, artifact in pages.items():
        page = path.read_text()
        first = re.search(
            r'<h2 id="([^"]+)"', main_content(page).split("</h1>", 1)[1]
        ).group(1)
        assert_opens_on_first_section(page, first)
        about = about_section(page)
        from src.core.public_site import rewrite_public_urls

        url = artifact.digest_issue_url or "https://sentrydigest.ricomanifesto.com/"
        expected = rewrite_public_urls(METHOD_HTML.format(url=_html.escape(url)))
        assert expected in about, path.name
        if artifact.source_coverage is not None:
            schema_five += 1
            notice = coverage_notice_html(artifact.source_coverage)
            assert page.count(notice) == 1 and notice in about, path.name
        assert ("cve-history-summary" in about) == (
            path.name == "index.html" and any(f.cve_ids for f in artifact.findings)
        ), path.name
    assert schema_five >= 6


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_archive_cache_cold_and_warm_builds_and_checks_are_byte_identical(
    tmp_path, monkeypatch
):
    cache_path = tmp_path / "cache" / "site-build-v1.json"
    monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(cache_path))

    finding = ("Flaw (CVE-2026-1212)", ["CVE-2026-1212"], HIGH_POTENTIAL, [SRC_A])
    archived = {d: history_report(d, [finding]) for d in ("2026-08-14", "2026-08-15")}
    current = history_report("2026-08-20", [finding])

    cold_site = build_history(tmp_path / "cold", current, archived)
    assert cache_path.is_file()
    cold_snapshot = _snapshot_tree(cold_site)

    render_calls: list[str] = []
    parse_calls: list[str] = []
    real_render = site_builder._render_report_page
    real_parse = site_builder.parse_report_artifact

    def spy_render(artifact, *args, **kwargs):
        render_calls.append(artifact.report_date.isoformat())
        return real_render(artifact, *args, **kwargs)

    def spy_parse(source):
        parsed = real_parse(source)
        parse_calls.append(parsed.report_date.isoformat())
        return parsed

    monkeypatch.setattr(site_builder, "_render_report_page", spy_render)
    monkeypatch.setattr(site_builder, "parse_report_artifact", spy_parse)

    warm_site = build_history(tmp_path / "warm", current, archived)
    assert _snapshot_tree(warm_site) == cold_snapshot
    assert render_calls == ["2026-08-20"]
    assert parse_calls == ["2026-08-20"]

    render_calls.clear()
    parse_calls.clear()
    assert (
        check_site(
            report_path=tmp_path / "warm" / "index.md",
            output_path=warm_site,
            template_path=ROOT / "site",
        )
        == []
    )
    assert render_calls == ["2026-08-20"]
    assert parse_calls == ["2026-08-20"]


def test_archive_cache_invalidates_on_template_asset_version_and_markdown_changes(
    tmp_path, monkeypatch
):
    cache_path = tmp_path / "cache" / "site-build-v1.json"
    monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(cache_path))

    templates = tmp_path / "templates"
    shutil.copytree(ROOT / "site", templates)

    finding = ("Flaw (CVE-2026-3434)", ["CVE-2026-3434"], HIGH_POTENTIAL, [SRC_A])
    output = tmp_path / "site"
    reports = output / "reports"
    reports.mkdir(parents=True)
    for day in ("2026-08-14", "2026-08-15"):
        (reports / f"{day}.md").write_text(history_report(day, [finding]))
    report_path = tmp_path / "index.md"
    report_path.write_text(history_report("2026-08-20", [finding]))

    build_site(report_path=report_path, output_path=output, template_path=templates)
    initial_cache = json.loads(cache_path.read_text())
    assert len(initial_cache["entries"]) == 2
    initial_keys = set(initial_cache["entries"])

    # 1. Template change invalidates cached archive pages and prunes stale keys.
    report_template = templates / "report.html"
    report_template.write_text(
        report_template.read_text() + "\n<!-- template-bump -->\n"
    )
    build_site(report_path=report_path, output_path=output, template_path=templates)
    for day in ("2026-08-14", "2026-08-15"):
        assert "<!-- template-bump -->" in (reports / f"{day}.html").read_text()
    after_template_keys = set(json.loads(cache_path.read_text())["entries"])
    assert len(after_template_keys) == 2
    assert after_template_keys.isdisjoint(initial_keys)

    # 2. asset_version change (via site.css) invalidates cached archive pages.
    old_html_14 = (reports / "2026-08-14.html").read_text()
    site_css = templates / "site.css"
    site_css.write_text(site_css.read_text() + "\n/* asset-version-bump */\n")
    build_site(report_path=report_path, output_path=output, template_path=templates)
    new_html_14 = (reports / "2026-08-14.html").read_text()
    assert new_html_14 != old_html_14
    after_asset_keys = set(json.loads(cache_path.read_text())["entries"])
    assert len(after_asset_keys) == 2
    assert after_asset_keys.isdisjoint(after_template_keys)

    # 3. Changing one archived Markdown re-renders only that archive and keeps the other cached.
    updated_finding = (
        "Updated Flaw (CVE-2026-3434)",
        ["CVE-2026-3434"],
        HIGH_UNKNOWN,
        [SRC_A],
    )
    (reports / "2026-08-14.md").write_text(
        history_report("2026-08-14", [updated_finding])
    )
    render_calls: list[str] = []
    real_render = site_builder._render_report_page

    def spy_render(artifact, *args, **kwargs):
        render_calls.append(artifact.report_date.isoformat())
        return real_render(artifact, *args, **kwargs)

    monkeypatch.setattr(site_builder, "_render_report_page", spy_render)
    build_site(report_path=report_path, output_path=output, template_path=templates)
    assert "Updated Flaw" in (reports / "2026-08-14.html").read_text()
    assert sorted(render_calls) == ["2026-08-14", "2026-08-20"]
    after_md_keys = set(json.loads(cache_path.read_text())["entries"])
    assert len(after_md_keys) == 2
    assert len(after_md_keys & after_asset_keys) == 1


# Builds one site in a new process and prints what that build loaded and read,
# next to what the cache key covers.
CACHE_KEY_PROBE = """
import json, sys
from pathlib import Path

started_with = set(sys.modules)
root, work = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(root))
opened = []

def watch(event, arguments):
    if event == "open" and isinstance(arguments[0], str):
        opened.append(arguments[0])

def repository_files(names):
    paths = {Path(name).resolve() for name in names}
    return sorted(
        path.relative_to(root).as_posix()
        for path in paths
        if path.is_relative_to(root)
        and path.suffix != ".pyc"
        and "site-packages" not in path.parts
    )

sys.addaudithook(watch)
import scripts.build_site as site_builder
from importlib.metadata import packages_distributions

real_digest = site_builder._archive_cache_base_digest
real_version = site_builder.version
hashed, hashed_packages = [], []

def recorded_version(name):
    hashed_packages.append(name)
    return real_version(name)

def recorded_digest(**arguments):
    start = len(opened)
    result = real_digest(**arguments)
    hashed.extend(opened[start:])
    del opened[start:]
    return result

site_builder.version = recorded_version
site_builder._archive_cache_base_digest = recorded_digest
site_builder.build_site(
    report_path=work / "index.md", output_path=work, template_path=root / "site"
)
loaded = {
    name: module
    for name, module in sys.modules.items()
    if name not in started_with and getattr(module, "__file__", None)
}
distributions = packages_distributions()
print(json.dumps({
    "used": repository_files([*opened, *(m.__file__ for m in loaded.values())]),
    "hashed": repository_files(hashed),
    "used_packages": sorted({
        distribution
        for name in loaded
        for distribution in distributions.get(name.partition(".")[0], ())
    }),
    "hashed_packages": sorted(hashed_packages),
}))
"""


def test_archive_cache_key_covers_everything_a_fresh_build_loads(tmp_path, monkeypatch):
    from src.core.source_coverage import coverage_markdown
    from test_prior_coverage import _archive_report
    from test_source_coverage import fixture

    _, coverage, body, header = fixture()
    with_coverage = header + body.rstrip() + "\n\n" + coverage_markdown(coverage)
    coverage_day = parse_report_artifact(with_coverage).report_date.isoformat()
    cve = "CVE-2026-1212"
    finding = ("Flaw (CVE-2026-1212)", [cve], HIGH_POTENTIAL, [SRC_A])
    versioned = {
        "title": "Flaw",
        "cves": [cve],
        "exploitation_status": "active",
        "reporting": [SRC_A],
    }
    archived = {
        "2026-08-14": history_report("2026-08-14", [finding], schema=1),
        "2026-08-15": history_report("2026-08-15", [finding]),
        "2026-08-16": _archive_report("2026-08-16", [versioned]),
        coverage_day: with_coverage,
    }
    (tmp_path / "reports").mkdir()
    for day, text in archived.items():
        (tmp_path / "reports" / f"{day}.md").write_text(text)
    current = with_coverage.replace(coverage_day, "2026-11-12")
    (tmp_path / "index.md").write_text(current)
    cache_path = tmp_path / "cache.json"
    monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(cache_path))

    result = subprocess.run(
        [sys.executable, "-B", "-c", CACHE_KEY_PROBE, str(ROOT), str(tmp_path)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout)

    # The probe rendered every page and saw modules, templates, data and packages.
    assert len(json.loads(cache_path.read_text())["entries"]) == len(archived)
    assert {
        "scripts/build_site.py",
        "src/core/report_rendering.py",
        "site/report.html",
        "contracts/reporting-connections-v1.json",
        "publication/site.json",
    } <= set(seen["used"])
    assert "markdown-it-py" in seen["used_packages"]

    missing_files = set(seen["used"]) - set(seen["hashed"])
    assert missing_files == set(), "files missing from the archive cache key"
    missing_packages = set(seen["used_packages"]) - set(seen["hashed_packages"])
    assert missing_packages == set(), "packages missing from the archive cache key"


def test_archive_cache_rebuilds_pages_when_python_or_a_package_changes(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(tmp_path / "cache.json"))
    finding = ("Flaw (CVE-2026-1212)", ["CVE-2026-1212"], HIGH_POTENTIAL, [SRC_A])
    archived = {"2026-08-14": history_report("2026-08-14", [finding])}
    current = history_report("2026-08-20", [finding])
    rendered: list[str] = []
    real_render = site_builder._render_report_page

    def spy_render(artifact, *args, **kwargs):
        rendered.append(artifact.report_date.isoformat())
        return real_render(artifact, *args, **kwargs)

    monkeypatch.setattr(site_builder, "_render_report_page", spy_render)

    def archived_page_was_rebuilt(name: str) -> bool:
        rendered.clear()
        build_history(tmp_path / name, current, archived)
        assert "2026-08-20" in rendered
        return "2026-08-14" in rendered

    assert archived_page_was_rebuilt("cold")
    assert not archived_page_was_rebuilt("warm")

    with monkeypatch.context() as changed:
        changed.setattr(site_builder.sys, "version", "3.99.0 (another build)")
        assert archived_page_was_rebuilt("python"), "Python version is not in the key"
    assert archived_page_was_rebuilt("python-restored")

    real_version = site_builder.version
    for package in site_builder.CACHE_PACKAGES:
        monkeypatch.setattr(
            site_builder,
            "version",
            lambda name, changed=package: (
                "999" if name == changed else real_version(name)
            ),
        )
        assert archived_page_was_rebuilt(package), f"{package} is not in the key"
        assert not archived_page_was_rebuilt(f"{package}-warm")


def test_archive_build_memory_does_not_grow_with_the_number_of_pages(
    tmp_path, monkeypatch
):
    finding = ("Flaw (CVE-2026-1212)", ["CVE-2026-1212"], HIGH_POTENTIAL, [SRC_A])
    long_text = "Archived prose about the flaw. " * 6000
    current = history_report("2026-08-30", [finding])

    def peak_memory(name: str, pages: int) -> int:
        archived = {
            day: history_report(day, [finding]).replace(
                "\nSummary.\n", f"\n{long_text}\n"
            )
            for day in (f"2026-08-{number:02d}" for number in range(1, pages + 1))
        }
        tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            site = build_history(tmp_path / name, current, archived)
            peak = tracemalloc.get_traced_memory()[1] - before
        finally:
            tracemalloc.stop()
        for day in archived:
            page = (site / "reports" / f"{day}.html").read_text()
            assert page.count("Archived prose about the flaw.") >= 6000
        return peak

    build_history(tmp_path / "first", current, {})  # Imports and one-time tables.
    for state in ("cold", "warm"):
        peaks = {}
        for pages in (3, 9):
            cache_path = tmp_path / f"{pages}.json"
            monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(cache_path))
            peaks[pages] = peak_memory(f"{state}-{pages}", pages)
            assert len(json.loads(cache_path.read_text())["entries"]) == pages
        # Six more pages are six more long texts, and none of them may stay.
        assert peaks[9] - peaks[3] < len(long_text), f"{state} build: {peaks}"


def test_archive_cache_recovers_from_corrupt_json_and_unwritable_path(
    tmp_path, monkeypatch
):
    finding = ("Flaw (CVE-2026-5656)", ["CVE-2026-5656"], HIGH_POTENTIAL, [SRC_A])
    archived = {"2026-08-14": history_report("2026-08-14", [finding])}
    current = history_report("2026-08-20", [finding])

    # Baseline with cache disabled.
    monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", "")
    baseline = build_history(tmp_path / "baseline", current, archived)
    baseline_snapshot = _snapshot_tree(baseline)

    # Corrupt JSON on disk recovers cleanly and rewrites valid cache JSON.
    corrupt_cache = tmp_path / "corrupt" / "site-build-v1.json"
    corrupt_cache.parent.mkdir(parents=True)
    corrupt_cache.write_text("{corrupt json")
    monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(corrupt_cache))

    recovered = build_history(tmp_path / "recovered", current, archived)
    assert _snapshot_tree(recovered) == baseline_snapshot
    repaired = json.loads(corrupt_cache.read_text())
    assert len(repaired["entries"]) == 1

    # Unwritable cache path (parent is a regular file) degrades silently.
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("file")
    monkeypatch.setenv(
        "SENTRYINSIGHT_SITE_CACHE_PATH", str(blocker / "site-build-v1.json")
    )
    degraded = build_history(tmp_path / "degraded", current, archived)
    assert _snapshot_tree(degraded) == baseline_snapshot


def test_archive_cache_mixes_new_and_kept_pages_and_ignores_a_cut_off_file(
    tmp_path, monkeypatch
):
    cache_path = tmp_path / "cache.json"
    finding = ("Flaw (CVE-2026-5656)", ["CVE-2026-5656"], HIGH_POTENTIAL, [SRC_A])
    edited = ("Edited (CVE-2026-5656)", ["CVE-2026-5656"], HIGH_POTENTIAL, [SRC_A])
    days = [f"2026-08-{number}" for number in range(11, 16)]
    archived = {day: history_report(day, [finding]) for day in days}
    current = history_report("2026-08-20", [finding])
    rendered: list[str] = []
    real_render = site_builder._render_report_page

    def spy_render(artifact, *args, **kwargs):
        rendered.append(artifact.report_date.isoformat())
        return real_render(artifact, *args, **kwargs)

    monkeypatch.setattr(site_builder, "_render_report_page", spy_render)

    def build(name: str) -> list[str]:
        monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", "")
        plain = _snapshot_tree(
            build_history(tmp_path / f"{name}-plain", current, archived)
        )
        monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(cache_path))
        rendered.clear()
        cached = _snapshot_tree(build_history(tmp_path / name, current, archived))
        assert cached == plain
        assert len(json.loads(cache_path.read_text())["entries"]) == len(archived)
        return sorted(rendered)[:-1]

    assert build("cold") == days
    # Edited pages sit between unchanged ones, so both kinds follow each other.
    for day in (days[1], days[3]):
        archived[day] = history_report(day, [edited])
    assert build("edited") == [days[1], days[3]]
    unchanged = cache_path.stat()
    assert build("warm") == []
    after_warm = cache_path.stat()
    assert (after_warm.st_ino, after_warm.st_mtime_ns) == (
        unchanged.st_ino,
        unchanged.st_mtime_ns,
    ), "an unchanged cache was written again"

    # A removed report leaves the cache, and one damaged line costs one page.
    archived.pop(days.pop(2))
    assert build("removed") == []
    lines = cache_path.read_bytes().splitlines(keepends=True)
    lines[2] = lines[2][:200] + b"\n"
    cache_path.write_bytes(b"".join(lines))
    assert build("damaged") == [days[2]]

    complete = cache_path.read_bytes()
    for name, length in (("half", len(complete) // 2), ("unclosed", -4)):
        cache_path.write_bytes(complete[:length])
        assert build(name) == days


@pytest.mark.parametrize("marker", ["site-build-v3", "site-build-v40", ""])
def test_archive_cache_reads_only_its_own_version(marker, tmp_path, monkeypatch):
    cache_path = tmp_path / "cache.json"
    monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(cache_path))
    finding = ("Flaw (CVE-2026-5656)", ["CVE-2026-5656"], HIGH_POTENTIAL, [SRC_A])
    archived = {"2026-08-14": history_report("2026-08-14", [finding])}
    current = history_report("2026-08-20", [finding])
    fresh = _snapshot_tree(build_history(tmp_path / "fresh", current, archived))
    written = cache_path.read_text()
    version = site_builder.SITE_CACHE_SCHEMA_VERSION
    assert written.count(version) == 1
    assert written.count("August 14") > 0

    # The layout and the entry's key stay the same, so only the marker tells that
    # another version wrote the page.
    changed = written.replace("August 14", "Another version")
    cache_path.write_text(changed)
    reused = _snapshot_tree(build_history(tmp_path / "reused", current, archived))
    assert reused != fresh

    cache_path.write_text(changed.replace(version, marker))
    rebuilt = _snapshot_tree(build_history(tmp_path / "rebuilt", current, archived))
    assert rebuilt == fresh, "a page from another cache version was used"
    assert cache_path.read_text() == written


def test_archive_cache_failures_change_no_page_and_leave_no_file(tmp_path, monkeypatch):
    cache_path = tmp_path / "cache" / "site.json"
    finding = ("Flaw (CVE-2026-5656)", ["CVE-2026-5656"], HIGH_POTENTIAL, [SRC_A])
    archived = {
        day: history_report(day, [finding])
        for day in (f"2026-08-{number}" for number in range(11, 16))
    }
    current = history_report("2026-08-20", [finding])

    def build(name: str) -> dict[str, bytes]:
        pages = _snapshot_tree(build_history(tmp_path / name, current, archived))
        # Whatever went wrong, only the cache file itself may remain.
        left = [path.name for path in cache_path.parent.iterdir()]
        assert left == [cache_path.name], f"files left after {name}: {left}"
        return pages

    monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", "")
    plain = _snapshot_tree(build_history(tmp_path / "plain", current, archived))
    monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(cache_path))
    assert build("cold") == plain
    complete = cache_path.read_bytes()

    # The key cannot name a package's version, so the cache is left alone.
    def not_installed(name):
        raise site_builder.PackageNotFoundError(name)

    with monkeypatch.context() as broken:
        broken.setattr(site_builder, "version", not_installed)
        assert build("unknown-package") == plain
    assert cache_path.read_bytes() == complete

    # The new file cannot take the old one's place.
    def refused(*_paths):
        raise OSError("read-only")

    cache_path.write_bytes(b"{damaged")
    with monkeypatch.context() as broken:
        broken.setattr(site_builder.os, "replace", refused)
        assert build("failed-write") == plain
    assert cache_path.read_bytes() == b"{damaged"

    # Another program empties the file after the first page was read from it.
    cache_path.write_bytes(complete)
    real_deserialize = site_builder._deserialize_archive_entry

    def emptied_after_reading(entry):
        cache_path.write_bytes(b"")
        return real_deserialize(entry)

    with monkeypatch.context() as broken:
        broken.setattr(
            site_builder, "_deserialize_archive_entry", emptied_after_reading
        )
        assert build("emptied") == plain
    assert cache_path.read_bytes() == b""
    assert build("rebuilt") == plain
    assert len(json.loads(cache_path.read_text())["entries"]) == len(archived)


def test_unknown_exploitation_badge_uses_unconfirmed_per_cve_framing(tmp_path):
    report = REPORT.replace(
        "- **Exploitation Status**: active", "- **Exploitation Status**: unknown", 1
    )
    page = (build_fixture(tmp_path, report) / "index.html").read_text()
    expected_desc = (
        "Cited sources did not directly confirm in-the-wild attacks for this "
        "specific CVE; check Status and vendor advisories."
    )

    assert 'data-exploitation-status="unknown"' in page
    assert (
        f'<span class="badge badge-exploitation-status" data-value="unknown" '
        f'title="{expected_desc}">Unconfirmed per CVE</span>' in page
    )
    assert (
        f'<span class="triage-badge badge badge-exploitation-status" data-value="unknown" '
        f'title="{expected_desc}">Unconfirmed per CVE</span>' in page
    )


def test_defender_triage_table_renders_ordered_summary_without_extra_headings_or_ids(
    tmp_path,
):
    page = (build_fixture(tmp_path) / "index.html").read_text()
    content = main_content(page)

    details_pos = content.index(
        '<h2 id="active-exploitation-details">Active Exploitation Details</h2>'
    )
    triage_pos = content.index(
        '<div class="triage-summary" role="region" aria-label="Findings triage summary">'
    )
    legend_pos = content.index('<details class="badge-legend">')
    assert details_pos < triage_pos < legend_pos

    triage_block = content[triage_pos:legend_pos]
    assert "<h2" not in triage_block and "<h3" not in triage_block
    assert 'class="triage-table-scroll"' in triage_block
    assert '<table class="triage-table"' in triage_block
    for column in ("Finding", "CVEs", "Severity", "Exploitation", "Action"):
        assert f'<th scope="col">{column}</th>' in triage_block

    links = re.findall(
        r'<a class="triage-finding-link" href="#([^"]+)">([^<]+)</a>', triage_block
    )
    assert links == [
        ("example-vulnerability-cve-2026-1234", "Example vulnerability"),
        (
            "vulnerability-without-an-assigned-cve",
            "Vulnerability without an assigned CVE",
        ),
    ]
    assert (
        '<span class="triage-cve">CVE-2026-1234</span>, '
        '<span class="triage-cve">CVE-2026-12345678</span>' in triage_block
    )
    assert '<span class="triage-cve-none">None listed</span>' in triage_block
    assert 'id="cve-' not in triage_block
    assert 'id="finding-cve-' not in triage_block

    ids = re.findall(r'\bid="([^"]+)"', page)
    assert len(ids) == len(set(ids))
    assert page.count('id="cve-2026-1234"') == 1
    assert page.count('id="cve-2026-12345678"') == 1


def test_heading_anchor_is_revealed_on_hover_and_keyboard_focus(tmp_path):
    output_path = build_fixture(tmp_path)
    css = (output_path / "assets" / "site.css").read_text()

    reveal_rule = re.search(
        r"\.finding-heading:hover \.heading-anchor,\s*"
        r"\.finding-heading:focus-within \.heading-anchor,\s*"
        r"\.heading-anchor:hover,\s*"
        r"\.heading-anchor:focus-visible\s*\{([^}]+)\}",
        css,
    )
    assert reveal_rule is not None
    assert "opacity: 1;" in reveal_rule.group(1)


def test_site_builder_generates_deterministic_llms_txt_and_alternate_links(tmp_path):
    finding = ("Flaw (CVE-2026-1234)", ["CVE-2026-1234"], HIGH_POTENTIAL, [SRC_A])
    # Create 12 archived days to verify llms.txt bounds archived links to latest 10 newest-first.
    archived_dates = [f"2026-08-{day:02d}" for day in range(1, 13)]
    archived = {day: history_report(day, [finding]) for day in archived_dates}
    site = build_history(tmp_path, history_report("2026-08-20", [finding]), archived)

    llms_path = site / "llms.txt"
    assert llms_path.is_file()
    llms_text = llms_path.read_text(encoding="utf-8")

    # Required canonical surfaces.
    for required_url in (
        "https://sentryinsight.ricomanifesto.com/index.md",
        "https://sentryinsight.ricomanifesto.com/current-findings.json",
        "https://sentryinsight.ricomanifesto.com/reports/index.json",
        "https://sentryinsight.ricomanifesto.com/reports/trends.json",
        "https://newsletter.ricomanifesto.com/",
        "https://newsletter.ricomanifesto.com/llms.txt",
        "https://sentrydigest.ricomanifesto.com/feed.xml",
        "https://grcinsight.ricomanifesto.com/index.md",
        "https://grcinsight.ricomanifesto.com/control-trends.json",
        "https://sentrysearch.ricomanifesto.com/llms.txt",
        "https://ricomanifesto.com/llms.txt",
    ):
        assert required_url in llms_text, required_url

    archived_md_urls = re.findall(
        r"https://sentryinsight\.ricomanifesto\.com/reports/(\d{4}-\d{2}-\d{2})\.md",
        llms_text,
    )
    assert archived_md_urls == [f"2026-08-{day:02d}" for day in range(12, 2, -1)]
    assert "2026-08-02.md" not in llms_text
    assert "2026-08-01.md" not in llms_text

    # Discovery <link rel="alternate"> tags on root, dated archive report, and archive index.
    root_html = (site / "index.html").read_text(encoding="utf-8")
    dated_html = (site / "reports" / "2026-08-12.html").read_text(encoding="utf-8")
    archive_html = (site / "reports" / "index.html").read_text(encoding="utf-8")

    llms_alt = '<link rel="alternate" type="text/plain" href="/llms.txt" title="LLM Context Index">'
    trends_alt = (
        '<link rel="alternate" type="application/json" href="/reports/trends.json" '
        'title="SentryInsight 30-Day Exploitation Trends (JSON)">'
    )
    assert llms_alt in root_html
    assert llms_alt in dated_html
    assert llms_alt in archive_html
    assert trends_alt in archive_html
    assert '<link rel="alternate" type="text/markdown" href="/index.md"' in root_html
    assert (
        '<link rel="alternate" type="text/markdown" href="/reports/2026-08-12.md"'
        in dated_html
    )

    # check_site detects llms.txt drift.
    assert (
        check_site(
            report_path=tmp_path / "index.md",
            output_path=site,
            template_path=ROOT / "site",
        )
        == []
    )
    llms_path.write_text("stale llms index\n", encoding="utf-8")
    assert check_site(
        report_path=tmp_path / "index.md",
        output_path=site,
        template_path=ROOT / "site",
    ) == ["llms.txt"]


def test_site_builder_emits_and_checks_archive_trends_json_and_summary(tmp_path):
    finding_a = (
        "Gateway RCE (CVE-2026-1234)",
        ["CVE-2026-1234"],
        HIGH_POTENTIAL,
        [SRC_A],
    )
    finding_b = (
        "Portal Auth Bypass (CVE-2026-5678)",
        ["CVE-2026-5678"],
        HIGH_POTENTIAL,
        [SRC_B],
    )
    site = build_history(
        tmp_path,
        history_report("2026-08-20", [finding_a, finding_b]),
        {
            "2026-07-01": history_report("2026-07-01", [finding_a]),
            "2026-08-19": history_report("2026-08-19", [finding_a]),
        },
    )

    trends_path = site / "reports" / "trends.json"
    assert trends_path.is_file()
    trends = json.loads(trends_path.read_text(encoding="utf-8"))
    assert type(trends["schema_version"]) is int
    assert trends["schema_version"] == 1
    assert trends["as_of_report_date"] == "2026-08-20"
    assert trends["corpus_report_dates"] == 3
    assert trends["current_window"]["report_date_count"] == 2
    assert trends["current_window"]["newly_observed_cve_count"] == 1
    assert trends["prior_window_comparison"]["comparison_state"] == "unmeasured"
    assert (
        trends["prior_window_comparison"]["unmeasured_reason"]
        == "archive_starts_within_prior_window"
    )
    assert trends["recurring_cves"] == [
        {
            "cve_id": "CVE-2026-1234",
            "window_report_dates": 2,
            "total_archive_dates": 3,
            "first_reported_date": "2026-07-01",
            "latest_reported_date": "2026-08-20",
            "latest_report_url": "https://sentryinsight.ricomanifesto.com/#cve-2026-1234",
        }
    ]

    archive_html = (site / "reports" / "index.html").read_text(encoding="utf-8")
    assert 'id="archive-trends-30d"' in archive_html
    assert 'href="trends.json"' in archive_html
    assert 'href="../index.html#cve-2026-1234"' in archive_html

    assert (
        check_site(
            report_path=tmp_path / "index.md",
            output_path=site,
            template_path=ROOT / "site",
        )
        == []
    )
    trends_path.write_text('{"schema_version": 1}\n', encoding="utf-8")
    assert check_site(
        report_path=tmp_path / "index.md",
        output_path=site,
        template_path=ROOT / "site",
    ) == ["reports/trends.json"]


def test_site_builder_renders_sentrysearch_cve_handoff_links(tmp_path):
    from urllib.parse import parse_qs, urlsplit

    finding = (
        "Gateway flaw (CVE-2026-1234)",
        ["CVE-2026-1234", "CVE-2026-5678"],
        ("critical", "active", "patch"),
        [SRC_A],
    )
    no_cve = ("Unnumbered campaign", [], HIGH_POTENTIAL, [SRC_B])
    site = build_history(
        tmp_path,
        history_report("2026-08-20", [finding, no_cve]),
        {"2026-08-19": history_report("2026-08-19", [finding])},
    )

    for page_path, expected_url, expected_title in (
        (
            site / "index.html",
            "https://sentryinsight.ricomanifesto.com/",
            "SentryInsight report for Thursday, August 20, 2026",
        ),
        (
            site / "reports" / "2026-08-19.html",
            "https://sentryinsight.ricomanifesto.com/reports/2026-08-19.html",
            "SentryInsight report for Wednesday, August 19, 2026",
        ),
    ):
        page = page_path.read_text(encoding="utf-8")
        matches = re.findall(
            r'<a class="cve-handoff-link" href="([^"]+)" target="_blank" '
            r'rel="noopener noreferrer" aria-label="([^"]+)">([^<]+)</a>',
            page,
        )
        assert len(matches) == 2
        for (raw_href, aria_label, text), expected_cve in zip(
            matches, ("CVE-2026-1234", "CVE-2026-5678"), strict=True
        ):
            href = _html.unescape(raw_href)
            parsed = urlsplit(href)
            assert parsed.scheme == "https"
            assert parsed.netloc == "sentrysearch.ricomanifesto.com"
            assert parsed.path == "/generate"
            params = parse_qs(parsed.query, strict_parsing=True)
            assert params == {
                "target": [expected_cve],
                "seed_source": ["sentryinsight"],
                "seed_url": [expected_url],
                "seed_title": [expected_title],
            }
            assert aria_label == f"Investigate {expected_cve} in SentrySearch"
            assert text == f"Investigate {expected_cve} in SentrySearch"


def test_archive_cache_rejects_malformed_schema5_source_coverage_and_recomputes(
    tmp_path, monkeypatch
):
    from src.core.source_coverage import coverage_markdown
    from test_source_coverage import fixture

    _, coverage, body, header = fixture()
    schema5_md = header + body.rstrip() + "\n\n" + coverage_markdown(coverage)
    schema5_artifact = parse_report_artifact(schema5_md)
    valid_entry = site_builder._serialize_archive_entry(
        schema5_artifact, "<html></html>"
    )

    deserialized = site_builder._deserialize_archive_entry(valid_entry)
    assert deserialized is not None
    restored_artifact, restored_html = deserialized
    assert restored_html == "<html></html>"
    assert restored_artifact.source_coverage is not None
    for row in restored_artifact.source_coverage["plan"]["sources"]:
        assert isinstance(row["reason_codes"], list)
        assert isinstance(row["metadata_cves"], list)

    def _mutated(mutate):
        payload = json.loads(json.dumps(valid_entry))
        mutate(payload)
        return payload

    malformed_cases = [
        # Missing fields from pre-v3 cache entries.
        _mutated(
            lambda p: p["artifact"]["source_coverage"]["plan"]["sources"][0].pop(
                "reason_codes"
            )
        ),
        _mutated(
            lambda p: p["artifact"]["source_coverage"]["plan"]["sources"][0].pop(
                "metadata_cves"
            )
        ),
        # Wrong container/element types for reason_codes and metadata_cves.
        _mutated(
            lambda p: p["artifact"]["source_coverage"]["plan"]["sources"][
                0
            ].__setitem__("reason_codes", "source_cve_limit_exceeded")
        ),
        _mutated(
            lambda p: p["artifact"]["source_coverage"]["plan"]["sources"][
                0
            ].__setitem__("reason_codes", [123])
        ),
        _mutated(
            lambda p: p["artifact"]["source_coverage"]["plan"]["sources"][
                0
            ].__setitem__("metadata_cves", "CVE-2026-1234")
        ),
        _mutated(
            lambda p: p["artifact"]["source_coverage"]["plan"]["sources"][
                0
            ].__setitem__("metadata_cves", [None])
        ),
        # Wrong types for other source-row or coverage fields.
        _mutated(
            lambda p: p["artifact"]["source_coverage"]["plan"]["sources"][
                0
            ].__setitem__("cves", "CVE-2026-1234")
        ),
        _mutated(
            lambda p: p["artifact"]["source_coverage"]["plan"]["sources"][
                0
            ].__setitem__("links", {"href": "https://example.com"})
        ),
        _mutated(
            lambda p: p["artifact"]["source_coverage"]["plan"]["sources"][
                0
            ].__setitem__("url", 404)
        ),
        _mutated(
            lambda p: p["artifact"]["source_coverage"]["plan"].__setitem__(
                "sources", ["not-a-row"]
            )
        ),
        _mutated(
            lambda p: p["artifact"]["source_coverage"].__setitem__(
                "cited_source_keys", "source-abc"
            )
        ),
    ]
    for bad_entry in malformed_cases:
        assert site_builder._deserialize_archive_entry(bad_entry) is None

    # End-to-end: a cache containing a corrupted schema-5 entry recomputes from Markdown.
    cache_path = tmp_path / "cache" / "site-build-v3.json"
    monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(cache_path))

    archived = {schema5_artifact.report_date.isoformat(): schema5_md}
    current_md = history_report(
        "2026-12-30", [("Flaw", ["CVE-2026-9001"], HIGH_POTENTIAL, [SRC_A])]
    )
    clean_site = build_history(tmp_path / "clean", current_md, archived)
    clean_snapshot = _snapshot_tree(clean_site)

    # Corrupt the cached entry by stripping reason_codes and metadata_cves.
    raw_cache = json.loads(cache_path.read_text(encoding="utf-8"))
    for entry in raw_cache["entries"].values():
        for row in entry["artifact"]["source_coverage"]["plan"]["sources"]:
            row.pop("reason_codes", None)
            row.pop("metadata_cves", None)
    first_line, *_, last_line = cache_path.read_text(encoding="utf-8").splitlines()
    entry_lines = ",\n".join(
        json.dumps({key: entry}, separators=(",", ":"))[1:-1]
        for key, entry in raw_cache["entries"].items()
    )
    cache_path.write_text(
        f"{first_line}\n{entry_lines}\n{last_line}\n", encoding="utf-8"
    )
    assert json.loads(cache_path.read_text(encoding="utf-8")) == raw_cache

    parse_calls: list[str] = []
    real_parse = site_builder.parse_report_artifact

    def spy_parse(text: str):
        parsed = real_parse(text)
        parse_calls.append(parsed.report_date.isoformat())
        return parsed

    monkeypatch.setattr(site_builder, "parse_report_artifact", spy_parse)
    repaired_site = build_history(tmp_path / "repaired", current_md, archived)
    assert _snapshot_tree(repaired_site) == clean_snapshot
    assert schema5_artifact.report_date.isoformat() in parse_calls

    repaired_cache = json.loads(cache_path.read_text(encoding="utf-8"))
    assert repaired_cache["schema_version"] == "site-build-v4"
    for entry in repaired_cache["entries"].values():
        for row in entry["artifact"]["source_coverage"]["plan"]["sources"]:
            assert isinstance(row["reason_codes"], list)
            assert isinstance(row["metadata_cves"], list)

    # A cache file from an earlier version at the configured path is never reused.
    for legacy_version in ("site-build-v2", "site-build-v3"):
        legacy_cache = tmp_path / "legacy" / f"{legacy_version}.json"
        legacy_cache.parent.mkdir(parents=True, exist_ok=True)
        legacy_cache.write_text(
            json.dumps(
                {"schema_version": legacy_version, "entries": raw_cache["entries"]}
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(legacy_cache))
        parse_calls.clear()
        upgraded_site = build_history(tmp_path / legacy_version, current_md, archived)
        assert _snapshot_tree(upgraded_site) == clean_snapshot
        assert schema5_artifact.report_date.isoformat() in parse_calls
        upgraded_cache = json.loads(legacy_cache.read_text(encoding="utf-8"))
        assert upgraded_cache["schema_version"] == "site-build-v4"


def test_reduced_motion_scroll_and_transition_guards_synced():
    site_css = (ROOT / "site" / "site.css").read_text()
    assets_css = (ROOT / "assets" / "site.css").read_text()
    assert site_css == assets_css

    reduced_blocks = re.findall(
        r"@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{([\s\S]*?)\n\}",
        assets_css,
    )
    assert reduced_blocks, "missing prefers-reduced-motion media query"
    combined = "\n".join(reduced_blocks)
    assert re.search(r"html\s*\{[^}]*scroll-behavior:\s*auto;", combined)
    for declaration in (
        "animation-duration: 0.01ms !important;",
        "animation-iteration-count: 1 !important;",
        "transition-duration: 0.01ms !important;",
        "scroll-behavior: auto !important;",
    ):
        assert declaration in combined


def test_site_builder_renders_newsletter_footer_cta_without_mutating_dated_archives(
    tmp_path,
):
    finding = ("Flaw (CVE-2026-1234)", ["CVE-2026-1234"], HIGH_POTENTIAL, [SRC_A])
    site = build_history(
        tmp_path,
        history_report("2026-08-20", [finding]),
        {"2026-08-19": history_report("2026-08-19", [finding])},
    )

    root_html = (site / "index.html").read_text(encoding="utf-8")
    footer = root_html.split('<footer class="site-footer">', maxsplit=1)[1].split(
        "</footer>", maxsplit=1
    )[0]
    assert (
        '<nav class="site-footer-surfaces" aria-label="Related portfolio surfaces">'
        in footer
    )
    assert (
        '<a class="footer-newsletter" href="https://newsletter.ricomanifesto.com/">'
        'Email briefing <span aria-hidden="true">→</span> Security &amp; GRC Notes</a>'
        in footer
    )
    for href, label in (
        ("https://sentrydigest.ricomanifesto.com/", "SentryDigest"),
        ("https://grcinsight.ricomanifesto.com/", "GRCInsight"),
        ("https://sentrysearch.ricomanifesto.com/", "SentrySearch"),
        ("https://ricomanifesto.com/", "ricomanifesto.com"),
    ):
        assert f'<a href="{href}">{label}</a>' in footer
    assert len(re.findall(r'href="[^"]+\.md"', footer)) == 1

    # Dated archived snapshots keep their frozen footer without the live CTA.
    archived_path = site / "reports" / "2026-08-19.html"
    archived_before = archived_path.read_bytes()
    archived_html = archived_before.decode("utf-8")
    assert "site-footer-surfaces" not in archived_html
    assert "footer-newsletter" not in archived_html
    assert "https://newsletter.ricomanifesto.com/" not in archived_html

    # Rebuilding leaves unchanged dated archive HTML untouched on disk.
    archived_mtime_before = archived_path.stat().st_mtime_ns
    build_site(
        report_path=tmp_path / "index.md",
        output_path=site,
        template_path=ROOT / "site",
    )
    assert archived_path.read_bytes() == archived_before
    assert archived_path.stat().st_mtime_ns == archived_mtime_before


def test_archive_page_emits_deterministic_search_metadata_and_filter_controls(
    tmp_path,
):
    findings_day1 = [
        (
            "Veeam Backup RCE (CVE-2026-9002)",
            ["CVE-2026-9002"],
            ("critical", "active", "patch"),
            [SRC_A],
        ),
        (
            "OpenEMR Auth Bypass (CVE-2026-9001)",
            ["CVE-2026-9001"],
            ("high", "potential", "mitigate"),
            [SRC_B],
        ),
    ]
    findings_day2 = [
        (
            "Exchange Edge Zero-Day",
            [],
            ("unknown", "unknown", "investigate"),
            [SRC_A],
        ),
    ]
    findings_current = [
        (
            "Veeam Backup RCE (CVE-2026-9002)",
            ["CVE-2026-9002"],
            ("critical", "active", "patch"),
            [SRC_A],
        ),
    ]
    site = build_history(
        tmp_path,
        history_report("2026-08-20", findings_current),
        {
            "2026-08-18": history_report("2026-08-18", findings_day1),
            "2026-08-19": history_report("2026-08-19", findings_day2),
        },
    )

    archive_html = (site / "reports" / "index.html").read_text(encoding="utf-8")
    manifest = json.loads((site / "reports" / "index.json").read_text(encoding="utf-8"))
    assert set(manifest["reports"][0].keys()) == {
        "report_date",
        "generated_at",
        "html_path",
        "markdown_path",
        "finding_count",
        "cve_count",
        "markdown_sha256",
    }

    assert (
        '<section class="archive-filter" aria-label="Filter archived reports">'
        in archive_html
    )
    assert 'id="archive-search"' in archive_html
    assert 'type="search"' in archive_html
    assert 'autocomplete="off"' in archive_html
    assert 'id="archive-severity"' in archive_html
    for value, label in (
        ("", "All severities"),
        ("critical", "Critical"),
        ("high", "High"),
        ("medium", "Medium"),
        ("low", "Low"),
        ("unknown", "Severity unknown"),
    ):
        assert f'<option value="{value}">{label}</option>' in archive_html
    assert 'id="archive-filter-reset"' in archive_html
    assert (
        '<p id="archive-filter-status" class="archive-filter-status" '
        'role="status" aria-live="polite">Showing all 2 retained reports.</p>'
        in archive_html
    )
    assert 'id="archive-filter-empty"' in archive_html
    assert archive_html.index('class="archive-filter"') < archive_html.index(
        'id="archive-list"'
    )

    items = re.findall(
        r'<li class="archive-item" '
        r'data-report-date="([^"]+)" '
        r'data-severities="([^"]*)" '
        r'data-cves="([^"]*)" '
        r'data-search="([^"]*)">',
        archive_html,
    )
    assert len(items) == 2

    date_19, sevs_19, cves_19, search_19 = items[0]
    assert date_19 == "2026-08-19"
    assert sevs_19 == "unknown"
    assert cves_19 == ""
    assert "2026-08-19" in search_19
    assert "wednesday, august 19, 2026" in search_19
    assert "exchange edge zero-day" in search_19
    assert "severity unknown" in search_19
    assert "investigate" in search_19

    date_18, sevs_18, cves_18, search_18 = items[1]
    assert date_18 == "2026-08-18"
    assert sevs_18 == "critical,high"
    assert cves_18 == "CVE-2026-9001,CVE-2026-9002"
    assert "2026-08-18" in search_18
    assert "tuesday, august 18, 2026" in search_18
    assert "veeam backup rce" in search_18
    assert "openemr auth bypass" in search_18
    assert "cve-2026-9001" in search_18
    assert "cve-2026-9002" in search_18
    assert "critical" in search_18
    assert "high" in search_18
    assert "patch" in search_18
    assert "mitigate" in search_18

    # Repeated CVE history rows carry filter attributes while keeping id prefix.
    assert (
        '<li id="history-cve-2026-9002" data-cve="CVE-2026-9002" '
        'data-severities="critical"' in archive_html
    )


def test_archive_page_omits_filter_controls_when_zero_archived_reports(tmp_path):
    site = build_fixture(tmp_path)
    archive_html = (site / "reports" / "index.html").read_text(encoding="utf-8")

    assert "No archived reports yet." in archive_html
    assert 'class="archive-filter"' not in archive_html
    assert 'id="archive-search"' not in archive_html
    assert 'id="archive-filter-empty"' not in archive_html


def test_archive_page_never_serves_stale_html_when_report_js_changes(
    tmp_path, monkeypatch
):
    cache_path = tmp_path / "cache" / "site-build-v3.json"
    monkeypatch.setenv("SENTRYINSIGHT_SITE_CACHE_PATH", str(cache_path))

    templates = tmp_path / "templates"
    shutil.copytree(ROOT / "site", templates)

    finding = ("Flaw (CVE-2026-3434)", ["CVE-2026-3434"], HIGH_POTENTIAL, [SRC_A])
    output = tmp_path / "site"
    reports = output / "reports"
    reports.mkdir(parents=True)
    (reports / "2026-08-14.md").write_text(history_report("2026-08-14", [finding]))
    report_path = tmp_path / "index.md"
    report_path.write_text(history_report("2026-08-20", [finding]))

    build_site(report_path=report_path, output_path=output, template_path=templates)
    initial_archive = (reports / "index.html").read_text(encoding="utf-8")

    report_js = templates / "report.js"
    report_js.write_text(
        report_js.read_text(encoding="utf-8") + "\n/* archive-js-bump */\n",
        encoding="utf-8",
    )
    build_site(report_path=report_path, output_path=output, template_path=templates)
    after_js = (reports / "index.html").read_text(encoding="utf-8")
    assert after_js != initial_archive
    assert "/* archive-js-bump */" in (output / "assets" / "report.js").read_text(
        encoding="utf-8"
    )


def test_rotation_refuses_a_conflicting_retained_edition(tmp_path):
    retained = tmp_path / "2026-08-13T132122Z.md"
    retained.write_text("other content")
    with pytest.raises(ArchiveConflictError, match=retained.stem):
        archive_previous_report(
            current_source=REPORT,
            next_report=parse_report_artifact(REPORT.replace("13:21:22", "14:00:00")),
            reports_path=tmp_path,
        )
    assert retained.read_text() == "other content"


@pytest.mark.parametrize(
    "replacement",
    [
        REPORT.replace("1234", "8765"),
        REPORT.replace("Example vulnerability", "Different finding"),
        REPORT.replace("13:21:22Z", "13:21:22.300Z"),
        REPORT.replace("report_date: 2026-08-13", "report_date: 2026-08-14"),
    ],
)
def test_edition_identity_cannot_change_under_an_existing_timestamp(
    tmp_path, replacement
):
    with pytest.raises(ArchiveConflictError, match="2026-08-13T132122Z"):
        archive_previous_report(
            current_source=REPORT,
            next_report=parse_report_artifact(replacement),
            reports_path=tmp_path,
        )
    assert not list(tmp_path.iterdir())


def test_same_day_rotation_cannot_republish_an_earlier_retained_edition(tmp_path):
    retained = tmp_path / "2026-08-13T132122Z.md"
    retained.write_text(REPORT)
    with pytest.raises(ArchiveConflictError, match="older"):
        archive_previous_report(
            current_source=REPORT.replace("13:21:22", "14:21:22"),
            next_report=parse_report_artifact(REPORT),
            reports_path=tmp_path / "stage",
            published_reports=tmp_path,
        )
    assert retained.read_text() == REPORT
    assert not (tmp_path / "stage").exists()


def test_site_builder_emits_robots_txt_and_canonical_json_ld_author(tmp_path):
    from src.core.report_rendering import _json_ld_script_payload

    finding = ("Flaw (CVE-2026-1234)", ["CVE-2026-1234"], HIGH_POTENTIAL, [SRC_A])
    site = build_history(
        tmp_path,
        history_report("2026-08-20", [finding]),
        {"2026-08-19": history_report("2026-08-19", [finding])},
    )

    robots_path = site / "robots.txt"
    expected_robots = (
        "User-agent: *\n"
        "Allow: /\n"
        "\n"
        "Sitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n"
    )
    assert robots_path.read_bytes() == expected_robots.encode("utf-8")

    expected_author = {
        "@type": "Person",
        "@id": "https://ricomanifesto.com/#michael-rico",
        "name": "Michael Rico",
        "url": "https://ricomanifesto.com/",
        "sameAs": [
            "https://github.com/ricomanifesto",
            "https://www.linkedin.com/in/ricomanifesto",
            "https://x.com/ricomanifesto",
        ],
    }

    def _extract_ld(page_path: Path) -> dict:
        match = re.search(
            r'<script type="application/ld\+json">(.*?)</script>',
            page_path.read_text(encoding="utf-8"),
            re.DOTALL,
        )
        assert match is not None
        return json.loads(match.group(1))

    root_ld = _extract_ld(site / "index.html")
    archive_ld = _extract_ld(site / "reports" / "index.html")
    dated_ld = _extract_ld(site / "reports" / "2026-08-19.html")
    assert root_ld["author"] == expected_author
    assert archive_ld["author"] == expected_author
    assert dated_ld["author"] == {
        "@type": "Person",
        "name": "Michael Rico",
        "url": "https://ricomanifesto.com/",
    }

    escaped = _json_ld_script_payload(
        {"note": "</script><!--<script>alert(1)&x</script>"}
    )
    assert "</" not in escaped
    assert "<!--" not in escaped
    assert "<" not in escaped
    assert ">" not in escaped
    assert "&" not in escaped
    assert json.loads(escaped) == {"note": "</script><!--<script>alert(1)&x</script>"}

    # check_site detects robots.txt drift.
    assert (
        check_site(
            report_path=tmp_path / "index.md",
            output_path=site,
            template_path=ROOT / "site",
        )
        == []
    )
    robots_path.write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")
    assert check_site(
        report_path=tmp_path / "index.md",
        output_path=site,
        template_path=ROOT / "site",
    ) == ["robots.txt"]


def test_archive_page_emits_social_card_and_rewritten_canonical_metadata(tmp_path):
    site = build_fixture(tmp_path)
    archive_html = (site / "reports" / "index.html").read_text(encoding="utf-8")
    head = archive_html.split("</head>", maxsplit=1)[0]

    canonical_url = "https://sentryinsight.ricomanifesto.com/reports/"
    social_image_url = (
        "https://sentryinsight.ricomanifesto.com/assets/social-preview.png"
    )

    assert f'<link rel="canonical" href="{canonical_url}">' in head
    assert f'<meta property="og:url" content="{canonical_url}">' in head
    assert f'<meta property="og:image" content="{social_image_url}">' in head
    assert '<meta name="twitter:card" content="summary_large_image">' in head
    assert '<meta name="twitter:title" content="SentryInsight Report Archive">' in head
    assert (
        '<meta name="twitter:description" '
        'content="Dated SentryInsight exploitation intelligence reports.">' in head
    )
    assert f'<meta name="twitter:image" content="{social_image_url}">' in head
    assert "ricomanifesto.github.io/SentryInsight" not in archive_html


def test_cross_surface_differential_parity_across_html_md_and_json(tmp_path):
    site_dir = tmp_path / "site"
    reports_dir = site_dir / "reports"
    reports_dir.mkdir(parents=True)

    prior_md = REPORT.replace("2026-08-13", "2026-08-12").replace(
        "CVE-2026-12345678", "CVE-2026-9999"
    )
    current_md = REPORT
    (reports_dir / "2026-08-12.md").write_text(prior_md, encoding="utf-8")
    current_path = tmp_path / "index.md"
    current_path.write_text(current_md, encoding="utf-8")

    build_site(
        report_path=current_path,
        output_path=site_dir,
        template_path=ROOT / "site",
    )

    # 1. Markdown twin oracle
    parsed_current = parse_report_artifact(current_md)
    md_finding_count = len(parsed_current.findings)
    md_cves = {cve for finding in parsed_current.findings for cve in finding.cve_ids}
    assert md_finding_count > 0
    assert md_cves

    # 2. Rendered HTML (#report-metadata + visible DOM headings & CVE chips)
    rendered_html = (site_dir / "index.html").read_text(encoding="utf-8")
    match = re.search(
        r'<script id="report-metadata" type="application/json">(.*?)</script>',
        rendered_html,
        re.S,
    )
    assert match is not None
    html_meta = json.loads(match.group(1))
    html_meta_cves = {
        cve for finding in html_meta["findings"] for cve in finding["cve_ids"]
    }
    dom_heading_count = rendered_html.count('class="finding-disclosure"')
    dom_chip_cves = set(
        re.findall(r'class="cve-chip"[^>]*>(CVE-\d{4}-\d+)<', rendered_html)
    )

    # 3. current-findings.json
    current_manifest = json.loads(
        (site_dir / "current-findings.json").read_text(encoding="utf-8")
    )
    manifest_cves = set(current_manifest["cve_ids"])

    # 4. reports/index.json
    archive_index = json.loads((reports_dir / "index.json").read_text(encoding="utf-8"))
    parsed_prior = parse_report_artifact(prior_md)
    prior_cves = {cve for finding in parsed_prior.findings for cve in finding.cve_ids}

    # 5. reports/trends.json
    trends = json.loads((reports_dir / "trends.json").read_text(encoding="utf-8"))
    expected_union_cves = md_cves | prior_cves

    assert html_meta["finding_count"] == md_finding_count == dom_heading_count
    assert current_manifest["finding_count"] == md_finding_count
    assert html_meta_cves == md_cves == dom_chip_cves == manifest_cves
    assert current_manifest["complete_cve_count"] == len(md_cves)
    assert (
        current_manifest["markdown_sha256"]
        == hashlib.sha256(current_md.encode("utf-8")).hexdigest()
    )

    assert len(archive_index["reports"]) == 1
    archived_entry = archive_index["reports"][0]
    assert archived_entry["report_date"] == "2026-08-12"
    assert archived_entry["finding_count"] == len(parsed_prior.findings)
    assert archived_entry["cve_count"] == len(prior_cves)
    assert (
        archived_entry["markdown_sha256"]
        == hashlib.sha256(prior_md.encode("utf-8")).hexdigest()
    )
    assert trends["current_window"]["distinct_cve_count"] == len(expected_union_cves)


def test_site_css_keeps_sentence_case_headers_toc_tree_and_primary_archive_stat(
    tmp_path,
):
    site = build_fixture(tmp_path)
    built_css = (site / "assets" / "site.css").read_text(encoding="utf-8")
    source_css = (ROOT / "site" / "site.css").read_text(encoding="utf-8")
    tracked_asset_css = (ROOT / "assets" / "site.css").read_text(encoding="utf-8")

    assert built_css == source_css == tracked_asset_css
    assert (
        (site / "assets" / "report.js").read_text(encoding="utf-8")
        == (ROOT / "site" / "report.js").read_text(encoding="utf-8")
        == (ROOT / "assets" / "report.js").read_text(encoding="utf-8")
    )
    assert "text-transform: uppercase" not in built_css
    assert ".desktop-toc a.finding-link" in built_css
    assert ".report-content table:not(.triage-table)" in built_css
    assert "font-weight: 550;" in built_css
    assert "font-weight: 600;" in built_css
    assert "text-wrap: balance;" in built_css
    assert "font-size: 1.03125rem;" in built_css
    assert ".brand-wordmark" in built_css

    archive_html = (site / "reports" / "index.html").read_text(encoding="utf-8")
    assert (
        '<div class="archive-trends-stat archive-trends-stat-primary">'
        "<dt>Distinct CVEs (30d)</dt>" in archive_html
    )
