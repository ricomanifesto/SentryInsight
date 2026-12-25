from pathlib import Path

from scripts.package_pages import package_pages

ROOT = Path(__file__).resolve().parents[1]


def test_pages_package_contains_only_finished_public_artifacts(tmp_path):
    output_path = tmp_path / "public"

    package_pages(repo_root=ROOT, output_path=output_path)

    assert {path.name for path in output_path.iterdir()} == {
        ".nojekyll",
        "assets",
        "contracts",
        "current-findings.json",
        "index.html",
        "index.md",
        "llms.txt",
        "reports",
        "robots.txt",
        "sitemap.xml",
    }
    assert (output_path / "robots.txt").read_bytes() == (
        b"User-agent: *\n"
        b"Allow: /\n"
        b"\n"
        b"Sitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n"
    )
    assert not (output_path / "site").exists()
    assert not (output_path / "tests").exists()
    assert not (output_path / "scripts").exists()
    assert not (output_path / "README.md").exists()
    assert not (output_path / ".github").exists()
    contract = Path("contracts/reporting-identity-v1.json")
    assert list((output_path / "contracts").iterdir()) == [output_path / contract]
    assert (output_path / contract).read_bytes() == (ROOT / contract).read_bytes()
    assert not list(output_path.rglob("*.py"))
    assert not list(output_path.rglob("*.yml"))
    assert not list(output_path.rglob("*.yaml"))
    assert not list(output_path.rglob("package*.json"))

    import json

    trends = json.loads((output_path / "reports" / "trends.json").read_text())
    assert type(trends["schema_version"]) is int
    assert trends["schema_version"] == 1
    assert trends["window_days"] == 30


def test_pages_package_rebuilds_deterministically_without_template_placeholders(
    tmp_path,
):
    first = tmp_path / "first"
    second = tmp_path / "second"

    package_pages(repo_root=ROOT, output_path=first)
    package_pages(repo_root=ROOT, output_path=second)

    first_files = {
        path.relative_to(first): path.read_bytes()
        for path in first.rglob("*")
        if path.is_file()
    }
    second_files = {
        path.relative_to(second): path.read_bytes()
        for path in second.rglob("*")
        if path.is_file()
    }
    assert first_files == second_files
    for relative_path, content in first_files.items():
        if relative_path.suffix == ".html":
            assert b"{{" not in content


def test_edition_links_survive_refresh_and_rollover_without_changing_daily_history(
    tmp_path,
):
    import json
    import shutil

    from scripts.build_site import archive_previous_report
    from src.core.report_artifact import parse_report_artifact
    from test_report_artifact import REPORT

    repo = tmp_path / "source"
    for directory in ("assets", "contracts", "site"):
        shutil.copytree(ROOT / directory, repo / directory)
    public = tmp_path / "public"
    reports = repo / "reports"
    reports.mkdir()
    (reports / "2026-08-13T132122Z-private.md").write_text("private")
    current = repo / "index.md"
    current.write_text(REPORT)
    package_pages(repo_root=repo, output_path=public)
    editions = public / "reports"
    morning = editions / "2026-08-13T132122Z.html"
    initial = morning.read_text()
    assert 'id="cve-2026-1234" class="cve-handoff-target"' in initial
    assert '"generated_at":"2026-08-13T13:21:22Z"' in initial
    assert 'href="2026-08-13T132122Z.md"' in initial
    assert 'src="../assets/report.js?' in initial
    assert not list(editions.glob("*private*"))

    evening = REPORT.replace("13:21:22", "20:00:00").replace("1234", "6789")
    tomorrow = evening.replace("2026-08-13", "2026-08-14")
    for source in (evening, tomorrow):
        for _ in range(2):
            archive_previous_report(
                current_source=current.read_text(),
                next_report=parse_report_artifact(source),
                reports_path=reports,
            )
        current.write_text(source)
        package_pages(repo_root=repo, output_path=public)
        assert morning.read_text() == initial
        assert morning.with_suffix(".md").read_text() == REPORT
        assert 'id="cve-2026-1234"' not in (public / "index.html").read_text()
        assert (editions / "2026-08-13T200000Z.md").read_text() == evening
        assert "T132122Z" not in (public / "sitemap.xml").read_text()
        history = json.loads((editions / "index.json").read_text())["reports"]
        assert [item["report_date"] for item in history] == (
            [] if source == evening else ["2026-08-13"]
        )
    assert (editions / "2026-08-13.md").read_text() == evening
    assert (editions / "2026-08-14T200000Z.html").is_file()


def test_packaging_rejects_misnamed_editions_before_replacing_public_tree(tmp_path):
    import shutil
    import pytest
    from scripts.build_site import ArchiveConflictError
    from test_report_artifact import REPORT

    for directory in ("assets", "contracts", "site"):
        shutil.copytree(ROOT / directory, tmp_path / directory)
    (tmp_path / "index.md").write_text(REPORT)
    public = tmp_path / "public"
    public.mkdir()
    (public / "index.html").write_text("last good")
    reports = tmp_path / "reports"
    reports.mkdir()
    retained = reports / "2026-08-13T121212Z.md"
    retained.write_text(REPORT)
    with pytest.raises(ArchiveConflictError):
        package_pages(repo_root=tmp_path, output_path=public)
    assert (public / "index.html").read_text() == "last good"
