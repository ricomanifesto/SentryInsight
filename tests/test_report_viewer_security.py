import html
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import html5lib
import pytest

from src.core.report_artifact import parse_report_artifact
from src.core.public_site import emitted_origin
from scripts.build_site import _display_title

REPORT = Path("index.md")
REPORT_PAGE = Path("index.html")
ARCHIVE_PAGE = Path("reports/index.html")
ARCHIVE_MANIFEST = Path("reports/index.json")
ROBOTS = Path("robots.txt")
SITEMAP = Path("sitemap.xml")
SITE_CSS = Path("assets/site.css")
SITE_JS = Path("assets/report.js")
DOMPURIFY_JS = Path("assets/vendor/dompurify.min.js")
PUBLIC_SITE_URL = emitted_origin("SentryInsight")
PUBLIC_ARCHIVE_URL = f"{PUBLIC_SITE_URL}reports/"
PUBLIC_DESCRIPTION = "Current exploitation intelligence for rapid defensive triage."


def extract_json_ld(page: str) -> dict:
    match = re.search(
        r'<script type="application/ld\+json">(.*?)</script>', page, re.DOTALL
    )
    assert match is not None
    return json.loads(match.group(1))


def test_public_pages_publish_canonical_identity_metadata_and_sitemap():
    report_page = REPORT_PAGE.read_text()
    archive_page = ARCHIVE_PAGE.read_text()

    assert f'<meta name="description" content="{PUBLIC_DESCRIPTION}">' in report_page
    assert f'<link rel="canonical" href="{PUBLIC_SITE_URL}">' in report_page
    assert f'<meta property="og:url" content="{PUBLIC_SITE_URL}">' in report_page
    assert '<meta name="twitter:card" content="summary_large_image">' in report_page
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

    report_identity = extract_json_ld(report_page)
    assert report_identity["@type"] == "WebSite"
    assert report_identity["name"] == "SentryInsight"
    assert report_identity["url"] == PUBLIC_SITE_URL
    assert report_identity["author"] == expected_author

    assert f'<link rel="canonical" href="{PUBLIC_ARCHIVE_URL}">' in archive_page
    assert f'<meta property="og:url" content="{PUBLIC_ARCHIVE_URL}">' in archive_page
    archive_identity = extract_json_ld(archive_page)
    assert archive_identity["@type"] == "CollectionPage"
    assert archive_identity["url"] == PUBLIC_ARCHIVE_URL
    assert archive_identity["author"] == expected_author

    assert ROBOTS.read_bytes() == (
        b"User-agent: *\n"
        b"Allow: /\n"
        b"\n"
        b"Sitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n"
    )

    sitemap = ET.parse(SITEMAP)
    namespace = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    locations = [element.text for element in sitemap.findall("s:url/s:loc", namespace)]
    archive_manifest = json.loads(ARCHIVE_MANIFEST.read_text())
    archived_urls = [
        f"{PUBLIC_ARCHIVE_URL}{entry['html_path']}"
        for entry in archive_manifest["reports"]
    ]
    assert locations == [PUBLIC_SITE_URL, PUBLIC_ARCHIVE_URL, *archived_urls]


def test_report_uses_artifact_owned_utc_time_metadata():
    artifact = parse_report_artifact(REPORT.read_text())
    page = REPORT_PAGE.read_text()
    generated_at_iso = artifact.generated_at.isoformat().replace("+00:00", "Z")
    generated_at_label = (
        artifact.generated_at.strftime("%B ")
        + str(artifact.generated_at.day)
        + artifact.generated_at.strftime(", %Y at %H:%M UTC")
    )

    assert f'<time datetime="{generated_at_iso}">{generated_at_label}</time>' in page


def assert_static_script_boundary(page: str) -> None:
    """Inspect executable surfaces, not security-report prose or JSON data."""
    document = html5lib.parse(page, namespaceHTMLElements=False)
    sources = []
    for script in document.iter():
        if not isinstance(script.tag, str):
            continue
        tag = script.tag.rsplit("}", 1)[-1]
        if tag == "link":
            for forbidden in ("marked", "jsdelivr", "unpkg"):
                assert forbidden not in script.get("href", "").casefold()
            continue
        if tag != "script":
            continue
        # Foreign-content scripts (for example SVG) are executable too.
        assert script.tag == "script"
        script_type = script.get("type", "").strip().casefold()
        source = script.get("src")
        if script_type in {"application/json", "application/ld+json"}:
            assert source is None
            json.loads(script.text or "")
            continue
        if source is not None:
            assert re.fullmatch(
                r"assets/(?:vendor/dompurify\.min|report)\.js(?:\?v=[a-f0-9]+)?", source
            )
            sources.append(source.split("?", 1)[0])
        for forbidden in ("marked", "jsdelivr", "unpkg"):
            assert forbidden not in (script.text or "").casefold()
    assert sorted(sources) == ["assets/report.js", "assets/vendor/dompurify.min.js"]


def test_static_script_boundary_allows_library_names_in_report_content():
    page = REPORT_PAGE.read_text().replace(
        "</body>",
        "<p>Exploitation is marked unknown. Reports may mention jsDelivr, unpkg, "
        "or the marked.parse API.</p>"
        '<script type="application/json">{"title":"marked via unpkg or jsDelivr",'
        '"api":"marked.parse"}</script>'
        "</body>",
    )
    assert_static_script_boundary(page)


@pytest.mark.parametrize(
    "runtime_script",
    [
        '<script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>',
        '<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/example/style.css">',
        "<svg><script>window.marked.parse(report)</script></svg>",
        "<script>window.marked.parse(report)</script>",
        '<script type="application/json" src="https://unpkg.com/marked"></script>',
    ],
)
def test_static_script_boundary_rejects_runtime_markdown(runtime_script):
    page = REPORT_PAGE.read_text().replace("</body>", runtime_script + "</body>")
    with pytest.raises(AssertionError):
        assert_static_script_boundary(page)


def test_static_builder_replaces_runtime_markdown_and_bundles_sanitization():
    page = REPORT_PAGE.read_text()
    renderer = Path("src/core/report_rendering.py").read_text()

    assert_static_script_boundary(page)
    assert 'src="assets/vendor/dompurify.min.js?' in page
    assert "DOMPurify.sanitize" in SITE_JS.read_text()
    assert (
        DOMPURIFY_JS.read_bytes() == Path("site/vendor/dompurify.min.js").read_bytes()
    )
    assert "Rendered report contains active content" in renderer


def test_report_keeps_secondary_markdown_access_in_the_footer():
    page = REPORT_PAGE.read_text()
    footer = page.split('<footer class="site-footer">', maxsplit=1)[1].split(
        "</footer>", maxsplit=1
    )[0]

    assert '<a class="footer-markdown" href="index.md">Report Markdown</a>' in footer


def test_report_has_clean_desktop_and_mobile_section_maps():
    artifact = parse_report_artifact(REPORT.read_text())
    page = REPORT_PAGE.read_text()

    # Section maps show the title without a suffix repeating its CVE chips.
    for finding in artifact.findings:
        title = html.escape(_display_title(finding))
        link = f'<a class="finding-link" href="#{finding.slug}">{title}</a>'
        assert page.count(link) == 2


def test_styles_guard_focus_and_print_layouts():
    css = SITE_CSS.read_text()

    assert ":focus-visible" in css
    assert "@media print" in css
    assert ".finding-body[hidden] { display: block; }" in css


def test_theme_control_saves_the_chosen_theme():
    script = SITE_JS.read_text()

    assert 'localStorage.setItem("sentryinsight-theme"' in script
