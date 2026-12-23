"""Acceptance for a built static artifact.

Not collected by the default `pytest tests` run: it needs a store produced by
scripts/build_static_artifact.py and the pinned source repository.

    STATIC_ARTIFACT_STORE=<store> STATIC_ARTIFACT_SOURCE=<repo> \\
        python -B -m pytest tests/static_artifact_acceptance.py -p no:cacheprovider
"""

import http.client
import json
import os
import re
import subprocess
import tempfile
import threading
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts.build_static_artifact import CurrentBuild, read_current_build
from scripts.package_pages import package_pages
from scripts.serve_static_artifact import create_artifact_server

from src.core.public_site import emitted_origin
from src.core.report_artifact import parse_report_artifact
from src.core.report_editions import edition_stem, is_edition_source
from src.core.report_rendering import _render_report_page

PUBLIC_ROOT = emitted_origin("SentryInsight")
STORE = os.environ.get("STATIC_ARTIFACT_STORE")
SOURCE = os.environ.get("STATIC_ARTIFACT_SOURCE")
CONTENT_TYPES = {
    "": "application/octet-stream",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".ico": "image/x-icon",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
}
NEGATIVE_ROUTES = [
    "/scripts/package_pages.py",
    "/scripts/build_site.py",
    "/package.json",
    "/playwright.config.js",
    "/pyproject.toml",
    "/uv.lock",
    "/README.md",
    "/site/report.html",
    "/tests/test_pages_package.py",
    "/test-results/",
    "/test-results/pages/index.html",
    "/.git/HEAD",
    "/.github/workflows/deploy-pages.yml",
    "/node_modules/",
    "/AGENTS.md",
    "/.env",
    "/src/",
    "/src/core/report_artifact.py",
    "/agent/",
    "/main.py",
    "/contracts/reporting-identity-verifier-v1.py",
    "/../pyproject.toml",
    "/assets/..%2f..%2fpyproject.toml",
    "/assets/",
    "/assets/vendor/",
    "/contracts/",
    "/reports/2026-01-01.html",
]

pytestmark = pytest.mark.skipif(
    not STORE or not SOURCE,
    reason="STATIC_ARTIFACT_STORE and STATIC_ARTIFACT_SOURCE are required",
)


@pytest.fixture(scope="module")
def current() -> CurrentBuild:
    return read_current_build(Path(str(STORE)), verify=True)


@pytest.fixture(scope="module")
def address(current: CurrentBuild) -> Iterator[tuple[str, int]]:
    server = create_artifact_server(
        root=current.artifact_dir,
        site="SentryInsight",
        inventory_digest=current.inventory_digest,
        port=0,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[0], server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def _get(address: tuple[str, int], path: str) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection(*address, timeout=10)
    connection.putrequest("GET", path, skip_accept_encoding=True)
    connection.endheaders()
    response = connection.getresponse()
    body = response.read()
    connection.close()
    return response.status, dict(response.getheaders()), body


def _files(root: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        assert not path.is_symlink(), path
        if path.is_file():
            files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def _pinned(revision: str, relative_path: str) -> bytes:
    return subprocess.run(
        ["git", "cat-file", "blob", f"{revision}:{relative_path}"],
        cwd=str(SOURCE),
        check=True,
        capture_output=True,
    ).stdout


def _ids(html: str) -> set[str]:
    return set(re.findall(r'\sid="([^"]+)"', html))


def test_inventory_equals_the_existing_packager_output(current):
    with tempfile.TemporaryDirectory(prefix="insight-baseline-") as temp_dir:
        baseline = Path(temp_dir) / "public"
        package_pages(repo_root=Path(str(SOURCE)), output_path=baseline)
        assert _files(current.artifact_dir) == _files(baseline)


def test_every_artifact_file_equals_the_committed_projection(current):
    revision = current.source_revision
    files = _files(current.artifact_dir)
    assert files.pop(".nojekyll") == b""

    # Edition pages are package-only projections. Reconstruct each one from
    # its pinned source, including the current edition's index.md alias.
    asset = re.search(
        rb'assets/report\.js\?v=([a-f0-9]+)"', _pinned(revision, "index.html")
    )
    assert asset
    names = subprocess.check_output(
        ["git", "ls-tree", "--name-only", revision + ":reports"],
        cwd=str(SOURCE),
        text=True,
    ).splitlines()
    editions = [f"reports/{name}" for name in names if is_edition_source(name)]
    for source in ["index.md", *editions]:
        data = _pinned(revision, source)
        artifact = parse_report_artifact(data.decode())
        stem = edition_stem(artifact.generated_at)
        markdown, page = f"reports/{stem}.md", f"reports/{stem}.html"
        assert source in ("index.md", markdown)
        if source == "index.md" and markdown in editions:
            assert data == _pinned(revision, markdown)
            continue
        assert files.pop(markdown) == data
        assert (
            files.pop(page)
            == _render_report_page(
                artifact,
                template_path=Path(str(SOURCE)) / "site",
                asset_version=asset[1].decode(),
                root_prefix="../",
                markdown_path=f"{stem}.md",
                canonical_url=f"{PUBLIC_ROOT}{page}",
                relative_age=False,
            ).encode()
        )

    for relative_path, content in files.items():
        assert content == _pinned(revision, relative_path), relative_path


def test_every_file_is_served_with_its_bytes_and_type(current, address):
    for relative_path, content in _files(current.artifact_dir).items():
        status, headers, body = _get(address, f"/{relative_path}")
        assert status == 200, relative_path
        assert body == content, relative_path
        assert headers["Content-Type"] == CONTENT_TYPES[Path(relative_path).suffix]
        assert headers["X-Static-Artifact"] == (
            f"SentryInsight {current.inventory_digest}"
        )
    for route in ["/", "/reports/"]:
        status, headers, _ = _get(address, route)
        assert status == 200, route
        assert headers["Content-Type"] == "text/html; charset=utf-8", route


def test_json_and_sitemap_resolve_inside_the_artifact(current, address):
    for path in current.artifact_dir.rglob("*.json"):
        json.loads(path.read_text())
    manifest = json.loads((current.artifact_dir / "current-findings.json").read_text())
    assert manifest["report_url"] == PUBLIC_ROOT
    trends = json.loads((current.artifact_dir / "reports" / "trends.json").read_text())
    assert type(trends["schema_version"]) is int
    assert trends["schema_version"] == 1
    assert trends["as_of_report_date"] == manifest["report_date"]
    for row in [*trends["recurring_cves"], *trends["newly_observed_cves"]]:
        url = row["latest_report_url"]
        assert url.startswith(PUBLIC_ROOT), url
        path_part = url[len(PUBLIC_ROOT) :].split("#", 1)[0]
        status, _, _ = _get(address, f"/{path_part}")
        assert status == 200, url
    namespace = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    locations = [
        element.text or ""
        for element in ET.parse(current.artifact_dir / "sitemap.xml").findall(
            "sm:url/sm:loc", namespace
        )
    ]
    assert locations[:2] == [PUBLIC_ROOT, f"{PUBLIC_ROOT}reports/"]
    for location in locations:
        assert location.startswith(PUBLIC_ROOT), location
        status, _, _ = _get(address, f"/{location[len(PUBLIC_ROOT):]}")
        assert status == 200, location


def test_current_and_archived_reports_keep_committed_anchors(current, address):
    revision = current.source_revision
    manifest = json.loads(_pinned(revision, "current-findings.json"))
    archive = json.loads(_pinned(revision, "reports/index.json"))
    newest, oldest = archive["reports"][0], archive["reports"][-1]

    for route, committed_path, canonical, finding_count, cves in [
        (
            "/",
            "index.html",
            PUBLIC_ROOT,
            manifest["finding_count"],
            manifest["cve_ids"],
        ),
        (
            f"/reports/{newest['html_path']}",
            f"reports/{newest['html_path']}",
            f"{PUBLIC_ROOT}reports/{newest['html_path']}",
            newest["finding_count"],
            None,
        ),
        (
            f"/reports/{oldest['html_path']}",
            f"reports/{oldest['html_path']}",
            f"{PUBLIC_ROOT}reports/{oldest['html_path']}",
            oldest["finding_count"],
            None,
        ),
    ]:
        status, _, body = _get(address, route)
        served = body.decode()
        committed = _pinned(revision, committed_path).decode()
        assert status == 200, route
        assert _ids(served) == _ids(committed), route
        assert len(re.findall(r'<h3 id="[^"]+"', served)) == finding_count, route
        assert f'<link rel="canonical" href="{canonical}"' in served, route
        for cve in cves or []:
            assert f'id="{cve.lower()}"' in served, (route, cve)
        if cves is None:
            dated_cves = set(re.findall(r'id="(cve-\d{4}-\d+)"', committed))
            assert dated_cves <= _ids(served), route


@pytest.mark.parametrize("route", NEGATIVE_ROUTES)
def test_implementation_private_and_unlisted_paths_return_404(address, route):
    status, _, _ = _get(address, route)
    assert status == 404
