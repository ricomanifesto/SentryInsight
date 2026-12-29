import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from scripts.build_static_artifact import (
    DEPLOY_CONFIG,
    BuildResult,
    StaticArtifactError,
    build_static_artifact,
    check_public_tree,
    read_current_build,
)
from scripts.package_pages import EXPECTED_TOP_LEVEL, package_pages

ROOT = Path(__file__).resolve().parents[1]
PACKAGER_INPUTS = (
    "config",
    "index.md",
    "reports",
    "site",
    "assets",
    "contracts",
    "scripts",
    "src",
    "publication/site.json",
)
GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=GIT_ENV,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _clone_packager_inputs(target: Path) -> None:
    _git(
        ROOT,
        "clone",
        "--quiet",
        "--shared",
        "--no-checkout",
        str(ROOT),
        str(target),
    )
    _git(target, "checkout", "--quiet", "HEAD", "--", *PACKAGER_INPUTS)
    changed = _git(ROOT, "diff", "--name-only", "HEAD", "--", *PACKAGER_INPUTS)
    untracked = _git(
        ROOT,
        "ls-files",
        "--others",
        "--exclude-standard",
        "--",
        *PACKAGER_INPUTS,
    )
    candidate_paths = list(
        dict.fromkeys(
            path.strip()
            for output in (changed, untracked)
            for path in output.splitlines()
            if path.strip()
        )
    )
    if candidate_paths:
        dirty_paths: list[str] = []
        for relative_path in candidate_paths:
            source_path = ROOT / relative_path
            dest_path = target / relative_path
            if source_path.is_file():
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_path, dest_path)
                dirty_paths.append(relative_path)
        if dirty_paths:
            _git(target, "add", "--force", "--", *dirty_paths)
            _git(
                target,
                "commit",
                "--quiet",
                "--no-gpg-sign",
                "-m",
                "Sync uncommitted packager inputs for fixture",
            )


class Fixture:
    def __init__(self, workspace: Path, template: Path) -> None:
        self.workspace = workspace
        self.source = workspace / "source"
        self.output = workspace / "store"
        self.receipts = workspace / "receipts"
        shutil.copytree(template, self.source, symlinks=True)
        self.revision = _git(self.source, "rev-parse", "HEAD")

    def build(self, **overrides):
        options = {
            "source": self.source,
            "revision": self.revision,
            "output": self.output,
            "receipts": self.receipts,
            **overrides,
        }
        return build_static_artifact(**options)

    def commit(self, message: str, *paths: str) -> str:
        _git(self.source, "add", "--force", "--", *paths)
        _git(self.source, "commit", "--quiet", "--no-gpg-sign", "-m", message)
        return _git(self.source, "rev-parse", "HEAD")

    def revise_template(self, comment: str) -> str:
        stylesheet = self.source / "site" / "site.css"
        stylesheet.write_text(stylesheet.read_text() + f"\n{comment}\n")
        return self.commit(comment, "site/site.css")

    def newest_report(self) -> Path:
        return sorted((self.source / "reports").glob("????-??-??.md"))[-1]


@pytest.fixture(scope="module")
def template() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="insight-artifact-template-") as temp_dir:
        source = Path(temp_dir) / "source"
        _clone_packager_inputs(source)
        yield source


@pytest.fixture
def fixture(template: Path) -> Iterator[Fixture]:
    with tempfile.TemporaryDirectory(prefix="insight-artifact-") as temp_dir:
        yield Fixture(Path(temp_dir), template)


@pytest.fixture(scope="module")
def first_build(template: Path) -> Iterator[tuple[Fixture, BuildResult]]:
    """One real build of the unchanged fixture revision; tests only copy it."""
    with tempfile.TemporaryDirectory(prefix="insight-artifact-first-") as temp_dir:
        builder = Fixture(Path(temp_dir), template)
        yield builder, builder.build()


@pytest.fixture
def accepted(fixture: Fixture, first_build: tuple[Fixture, BuildResult]) -> BuildResult:
    """Start the test's own store and receipts from the accepted first build."""
    builder, result = first_build
    assert result.source_revision == fixture.revision
    shutil.copytree(builder.output, fixture.output)
    shutil.copytree(builder.receipts, fixture.receipts)
    store, receipts = fixture.output.resolve(), fixture.receipts.resolve()
    return replace(
        result,
        artifact_dir=store / result.build_dir / "artifact",
        deploy_dir=store / result.build_dir / "deploy",
        receipt_path=receipts / result.receipt_path.name,
    )


def _current_digest(fixture: Fixture) -> str:
    return read_current_build(fixture.output).inventory_digest


def _snapshot(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_artifact_equals_the_existing_pages_package(fixture):
    result = fixture.build()
    baseline = fixture.workspace / "baseline"
    package_pages(repo_root=fixture.source, output_path=baseline)

    assert {path.name for path in result.artifact_dir.iterdir()} == EXPECTED_TOP_LEVEL
    retained = result.artifact_dir / "reports/2026-12-19T092120Z.html"
    page = retained.read_text()
    assert 'id="cve-2026-133146" class="cve-handoff-target"' in page
    assert '"generated_at":"2026-12-19T09:21:20Z"' in page
    assert '"report_date":"2026-12-19"' in page
    assert _snapshot(result.artifact_dir) == _snapshot(baseline)
    assert _current_digest(fixture) == result.inventory_digest
    assert not (fixture.output / ".lock").exists()
    assert sorted(path.name for path in fixture.output.iterdir()) == [
        "builds",
        "current.json",
    ]


def test_rebuild_into_another_store_is_byte_identical(fixture):
    first = fixture.build()
    second = fixture.build(output=fixture.workspace / "second-store")
    repeat = fixture.build()

    assert len(first.inventory_digest) == 64
    assert second.inventory_digest == first.inventory_digest
    assert _snapshot(second.artifact_dir) == _snapshot(first.artifact_dir)
    assert _snapshot(second.deploy_dir) == _snapshot(first.deploy_dir)
    assert repeat.reused_existing_build is True
    assert repeat.build_dir == first.build_dir


def test_deploy_layout_carries_only_version_and_artifact_bytes(fixture, accepted):
    result = accepted
    output_dir = result.deploy_dir / ".vercel" / "output"

    assert DEPLOY_CONFIG == {"version": 3}
    assert sorted(path.name for path in result.deploy_dir.iterdir()) == [".vercel"]
    assert sorted(path.name for path in output_dir.iterdir()) == [
        "config.json",
        "static",
    ]
    assert json.loads((output_dir / "config.json").read_text()) == {"version": 3}
    assert _snapshot(output_dir / "static") == _snapshot(result.artifact_dir)


def test_receipt_binds_site_revision_inventory_and_packager_command(fixture):
    result = fixture.build()
    receipt = json.loads(result.receipt_path.read_text())

    assert result.receipt_path.parent == fixture.receipts.resolve()
    assert receipt["site"] == "SentryInsight"
    assert receipt["source_revision"] == fixture.revision
    assert receipt["inventory_digest"] == result.inventory_digest
    assert receipt["file_count"] == result.file_count
    assert receipt["total_bytes"] == result.total_bytes
    lines = "".join(
        f"{entry['sha256']} {entry['bytes']} {entry['path']}\n"
        for entry in receipt["inventory"]
    )
    assert hashlib.sha256(lines.encode()).hexdigest() == result.inventory_digest
    assert receipt["inventory"] == sorted(
        receipt["inventory"], key=lambda entry: entry["path"].encode()
    )
    for entry in receipt["inventory"]:
        content = (result.artifact_dir / entry["path"]).read_bytes()
        assert entry["sha256"] == hashlib.sha256(content).hexdigest()
    assert receipt["deploy_layout"]["config"] == {"version": 3}
    deploy_layout = receipt["deploy_layout"]
    assert deploy_layout["static_inventory_digest"] == result.inventory_digest
    assert any(
        "scripts/package_pages.py" in " ".join(command["argv"])
        for command in receipt["commands"]
    )
    assert all(command["exit_status"] == 0 for command in receipt["commands"])
    names = [path.name for path in result.artifact_dir.rglob("*")]
    assert not [name for name in names if "receipt" in name]


def test_untracked_and_private_files_never_enter_the_artifact(fixture):
    baseline = fixture.workspace / "baseline"
    package_pages(repo_root=fixture.source, output_path=baseline)
    report = fixture.newest_report()
    planted = {
        ".env": "TOKEN=private\n",
        ".cache/site-build-v1.json": '{"entries": {}}\n',
        "AGENTS.md": "private\n",
        "test-results/x.html": "<p>private</p>\n",
        "build-receipt.json": '{"inventory_digest": "0"}\n',
        "reports/2099-01-01.md": report.read_text(),
        "reports/2099-01-01T091500Z.md": "private",
    }
    for relative_path, content in planted.items():
        target = fixture.source / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    (fixture.source / "assets" / "linked.png").symlink_to("logo.png")

    result = fixture.build()

    assert _snapshot(result.artifact_dir) == _snapshot(baseline)
    names = {path.name for path in result.artifact_dir.rglob("*")}
    assert not names & {
        ".env",
        ".cache",
        "site-build-v1.json",
        "AGENTS.md",
        "x.html",
        "build-receipt.json",
    }
    assert "2099-01-01.html" not in names
    assert "linked.png" not in names


def test_input_drift_fails_and_keeps_the_last_good_build(fixture, accepted):
    before = _snapshot(fixture.output)
    report = fixture.newest_report()
    report.write_text(report.read_text() + "\nLocal edit.\n")

    with pytest.raises(
        StaticArtifactError, match=rf"{report.name}.*differs from pinned"
    ):
        fixture.build()
    assert _snapshot(fixture.output) == before
    assert _current_digest(fixture) == accepted.inventory_digest


def test_staged_input_change_fails_even_when_the_worktree_matches(fixture):
    original = (fixture.source / "index.md").read_text()
    (fixture.source / "index.md").write_text(original + "\nStaged.\n")
    _git(fixture.source, "add", "index.md")
    (fixture.source / "index.md").write_text(original)

    with pytest.raises(StaticArtifactError, match=r"index\.md.*index differs"):
        fixture.build()


def test_missing_input_fails_and_keeps_the_last_good_build(fixture, accepted):
    before = _snapshot(fixture.output)
    (fixture.source / "site" / "report.html").unlink()

    with pytest.raises(StaticArtifactError, match=r"site/report\.html.*missing"):
        fixture.build()
    assert _snapshot(fixture.output) == before


def test_tracked_symlink_input_is_refused(fixture):
    link = fixture.source / "reports" / "2099-01-01.md"
    link.symlink_to(fixture.newest_report().name)
    revision = fixture.commit("symlink report", "reports/2099-01-01.md")

    with pytest.raises(StaticArtifactError, match=r"reports/2099-01-01\.md.*symlink"):
        fixture.build(revision=revision)


def test_packager_failure_on_malformed_report_keeps_the_last_good_build(
    fixture, accepted
):
    before = _snapshot(fixture.output)
    (fixture.source / "reports" / "2099-01-01.md").write_text("not a report\n")
    revision = fixture.commit("malformed report", "reports/2099-01-01.md")

    with pytest.raises(StaticArtifactError, match=r"package_pages\.py.*exit status"):
        fixture.build(revision=revision)
    assert _snapshot(fixture.output) == before
    assert _current_digest(fixture) == accepted.inventory_digest
    assert not [path for path in fixture.output.iterdir() if path.name.startswith(".")]


@pytest.mark.parametrize("hook", ["before_promote", "before_pointer_swap"])
def test_promotion_failure_keeps_the_accepted_build(fixture, accepted, hook):
    before = _snapshot(fixture.output / accepted.build_dir)
    revision = fixture.revise_template("/* revised */")

    def interrupt() -> None:
        raise RuntimeError(f"injected {hook}")

    with pytest.raises(RuntimeError, match=f"injected {hook}"):
        fixture.build(revision=revision, hooks={hook: interrupt})
    assert _current_digest(fixture) == accepted.inventory_digest
    assert _snapshot(fixture.output / accepted.build_dir) == before
    assert not [path for path in fixture.output.iterdir() if path.name.startswith(".")]


def _child_build(fixture: Fixture, revision: str, hook: str, body: str):
    script = "\n".join(
        [
            "import os, signal, sys, time",
            "from pathlib import Path",
            f"sys.path.insert(0, {str(ROOT)!r})",
            "from scripts.build_static_artifact import build_static_artifact",
            "def hook():",
            *(f"    {line}" for line in body.splitlines()),
            "build_static_artifact(",
            f"    source=Path({str(fixture.source)!r}),",
            f"    revision={revision!r},",
            f"    output=Path({str(fixture.output)!r}),",
            f"    receipts=Path({str(fixture.receipts)!r}),",
            f"    hooks={{{hook!r}: hook}},",
            ")",
        ]
    )
    return subprocess.Popen([sys.executable, "-B", "-c", script], env=GIT_ENV)


def test_interrupted_promotion_blocks_until_the_stale_lock_is_cleared(
    fixture, accepted
):
    before = _snapshot(fixture.output / accepted.build_dir)
    revision = fixture.revise_template("/* interrupted */")

    child = _child_build(
        fixture, revision, "before_pointer_swap", "os.kill(os.getpid(), signal.SIGKILL)"
    )
    assert child.wait(timeout=120) == -signal.SIGKILL
    assert _current_digest(fixture) == accepted.inventory_digest
    assert _snapshot(fixture.output / accepted.build_dir) == before
    with pytest.raises(
        StaticArtifactError, match=r"(?s)locked by pid \d+.*not running"
    ):
        fixture.build(revision=revision)

    (fixture.output / ".lock").unlink()
    recovered = fixture.build(revision=revision)
    assert recovered.inventory_digest != accepted.inventory_digest
    assert _current_digest(fixture) == recovered.inventory_digest
    assert not [p for p in fixture.output.iterdir() if p.name.startswith(".staging-")]


def test_second_writer_fails_while_the_first_holds_the_lock(fixture):
    paused = fixture.workspace / "paused"
    release = fixture.workspace / "release"
    child = _child_build(
        fixture,
        fixture.revision,
        "before_promote",
        f"Path({str(paused)!r}).touch()\n"
        f"while not Path({str(release)!r}).exists():\n"
        "    time.sleep(0.025)",
    )
    try:
        deadline = time.monotonic() + 120
        while not paused.exists():
            assert child.poll() is None
            assert time.monotonic() < deadline
            time.sleep(0.025)
        with pytest.raises(StaticArtifactError, match=r"locked by pid \d+"):
            fixture.build()
    finally:
        release.touch()
    assert child.wait(timeout=120) == 0
    assert _current_digest(fixture)


def test_public_tree_tripwire_refuses_private_and_unsafe_files(tmp_path):
    allowed = tmp_path / "allowed"
    (allowed / "reports").mkdir(parents=True)
    (allowed / ".nojekyll").write_text("")
    (allowed / "index.html").write_text("<p>ok</p>\n")
    check_public_tree(allowed)

    for relative_path in [
        ".env",
        "AGENTS.md",
        "reports/build-receipt.json",
        "reports/build.log",
        "reports/screenshot.png",
        "test-results/x.html",
        "reports/.hidden.html",
        "scripts/package_pages.py",
        "assets/site.css.map",
    ]:
        root = tmp_path / relative_path.replace("/", "_")
        target = root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("planted\n")
        pattern = relative_path.replace(".", r"\.")
        with pytest.raises(StaticArtifactError, match=pattern):
            check_public_tree(root)

    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "index.html").symlink_to(allowed / "index.html")
    with pytest.raises(StaticArtifactError, match=r"index\.html.*regular file"):
        check_public_tree(linked)


def test_size_ceiling_fails_explicitly(fixture):
    with pytest.raises(
        StaticArtifactError, match=r"exceeds the 1024-byte file ceiling"
    ):
        fixture.build(limits={"max_file_bytes": 1024, "max_total_bytes": 1 << 30})
    with pytest.raises(
        StaticArtifactError, match=r"total .* exceeds the 4096-byte ceiling"
    ):
        fixture.build(limits={"max_file_bytes": 1 << 30, "max_total_bytes": 4096})
    assert not (fixture.output / "current.json").exists()


def test_unsafe_outputs_and_revisions_are_refused(fixture):
    with pytest.raises(StaticArtifactError, match="inside the source tree"):
        fixture.build(output=fixture.source / "public")
    with pytest.raises(StaticArtifactError, match="inside the output store"):
        fixture.build(receipts=fixture.output / "receipts")
    with pytest.raises(StaticArtifactError, match="full commit id"):
        fixture.build(revision="HEAD")
    with pytest.raises(StaticArtifactError, match="not a commit"):
        fixture.build(revision="0" * 40)


@pytest.mark.parametrize(
    ("relative_path", "change", "expected"),
    [
        (
            "contracts/reporting-identity-v1.json",
            lambda text: text[:-8],
            r"contracts/reporting-identity-v1\.json is not valid JSON",
        ),
        (
            "index.md",
            lambda text: text + "\nSee [details](javascript:alert(1)).\n",
            r"(?s)report validation .*validate_report\.py.*exit status",
        ),
    ],
)
def test_invalid_committed_content_fails_and_keeps_the_accepted_build(
    fixture, accepted, relative_path, change, expected
):
    before = _snapshot(fixture.output)
    target = fixture.source / relative_path
    target.write_text(change(target.read_text()))
    revision = fixture.commit(f"invalid {relative_path}", relative_path)

    with pytest.raises(StaticArtifactError, match=expected):
        fixture.build(revision=revision)
    assert _snapshot(fixture.output) == before
    assert _current_digest(fixture) == accepted.inventory_digest


def test_report_validation_runs_before_packaging(accepted):
    receipt = json.loads(accepted.receipt_path.read_text())
    commands = [" ".join(command["argv"]) for command in receipt["commands"]]

    validation = [i for i, cmd in enumerate(commands) if "validate_report.py" in cmd]
    packaging = [i for i, cmd in enumerate(commands) if "package_pages.py" in cmd]
    assert validation and packaging
    assert validation[0] < packaging[0]


def test_tracked_docs_file_is_excluded_from_static_artifact(fixture, accepted):
    baseline = accepted
    doc_target = fixture.source / "docs" / "grounding-and-triage.md"
    doc_target.parent.mkdir(parents=True, exist_ok=True)
    doc_target.write_text("# Grounding and Triage Reference\n", encoding="utf-8")
    revision = fixture.commit(
        "add grounding reference doc", "docs/grounding-and-triage.md"
    )

    result = fixture.build(revision=revision)

    assert result.inventory_digest == baseline.inventory_digest
    assert not (result.artifact_dir / "docs").exists()
    assert not (result.deploy_dir / ".vercel" / "output" / "static" / "docs").exists()


def test_llms_txt_is_packaged_and_validated_in_static_artifact(accepted, tmp_path):
    from scripts.build_static_artifact import _check_content_syntax

    result = accepted
    llms_path = result.artifact_dir / "llms.txt"
    assert llms_path.is_file()
    llms_text = llms_path.read_text(encoding="utf-8")
    assert "https://sentryinsight.ricomanifesto.com/index.md" in llms_text
    assert "https://sentryinsight.ricomanifesto.com/reports/trends.json" in llms_text
    assert "https://newsletter.ricomanifesto.com/llms.txt" in llms_text
    assert "https://grcinsight.ricomanifesto.com/control-trends.json" in llms_text
    assert "\u2014" not in llms_text

    trends_path = result.artifact_dir / "reports" / "trends.json"
    assert trends_path.is_file()
    trends_payload = json.loads(trends_path.read_text(encoding="utf-8"))
    assert type(trends_payload["schema_version"]) is int
    assert trends_payload["schema_version"] == 1

    bad_trends_root = tmp_path / "bad_trends_schema"
    (bad_trends_root / "reports").mkdir(parents=True)
    bad_trends_bytes = b'{"schema_version": "1.0.0"}\n'
    (bad_trends_root / "reports" / "trends.json").write_bytes(bad_trends_bytes)
    with pytest.raises(StaticArtifactError, match="integer schema_version"):
        _check_content_syntax(
            bad_trends_root,
            [
                {
                    "path": "reports/trends.json",
                    "bytes": len(bad_trends_bytes),
                    "sha256": "",
                }
            ],
        )

    for bad_name, bad_bytes, match in (
        ("empty", b"   \n", "empty"),
        ("utf8", b"\xff\xfe", "UTF-8"),
        ("emdash", "Title \u2014 detail\n".encode("utf-8"), "em-dash"),
        ("promo", b"Check out [Virtual Event] summit\n", "virtual-event"),
    ):
        case_root = tmp_path / bad_name
        case_root.mkdir()
        (case_root / "llms.txt").write_bytes(bad_bytes)
        with pytest.raises(StaticArtifactError, match=match):
            _check_content_syntax(
                case_root, [{"path": "llms.txt", "bytes": len(bad_bytes), "sha256": ""}]
            )


def test_robots_txt_is_packaged_and_validated_in_static_artifact(accepted, tmp_path):
    from scripts.build_static_artifact import _check_content_syntax

    result = accepted
    robots_path = result.artifact_dir / "robots.txt"
    assert robots_path.is_file()
    expected_robots = (
        "User-agent: *\n"
        "Allow: /\n"
        "\n"
        "Sitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n"
    )
    assert robots_path.read_bytes() == expected_robots.encode("utf-8")

    # Empty Disallow: under User-agent: * remains valid per RFC 9309.
    valid_empty_disallow = tmp_path / "robots_empty_disallow"
    valid_empty_disallow.mkdir()
    valid_bytes = (
        b"User-agent: *\n"
        b"Allow: /\n"
        b"Disallow:\n"
        b"Sitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n"
    )
    (valid_empty_disallow / "robots.txt").write_bytes(valid_bytes)
    _check_content_syntax(
        valid_empty_disallow,
        [{"path": "robots.txt", "bytes": len(valid_bytes), "sha256": ""}],
    )


@pytest.mark.parametrize(
    ("bad_name", "bad_bytes", "match"),
    [
        ("utf8", b"\xff\xfe", "UTF-8"),
        ("empty", b"   \n", "empty"),
        (
            "missing_ua",
            b"Allow: /\nSitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n",
            "outside a User-agent group",
        ),
        (
            "empty_ua",
            b"User-agent:\nAllow: /\nSitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n",
            "User-agent must not be empty",
        ),
        (
            "missing_allow",
            b"User-agent: *\nSitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n",
            "Allow: /",
        ),
        ("missing_sitemap", b"User-agent: *\nAllow: /\n", "exactly one Sitemap"),
        (
            "wrong_sitemap",
            b"User-agent: *\nAllow: /\nSitemap: https://ricomanifesto.github.io/SentryInsight/sitemap.xml\n",
            "unexpected Sitemap",
        ),
        (
            "extra_foreign_sitemap",
            (
                b"User-agent: *\n"
                b"Allow: /\n"
                b"Sitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n"
                b"Sitemap: https://evil.example/sitemap.xml\n"
            ),
            "unexpected Sitemap",
        ),
        (
            "duplicate_sitemap",
            (
                b"User-agent: *\n"
                b"Allow: /\n"
                b"Sitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n"
                b"Sitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n"
            ),
            "exactly one Sitemap",
        ),
        (
            "disallow_root",
            b"User-agent: *\nDisallow: /\nAllow: /\nSitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n",
            "Disallow: /",
        ),
        (
            "disallow_wildcard",
            b"User-agent: *\nAllow: /\nDisallow: /*\nSitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n",
            "Disallow: /",
        ),
        (
            "disallow_reports_path",
            b"User-agent: *\nAllow: /\nDisallow: /reports/\nSitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n",
            "Disallow: /reports/",
        ),
        (
            "disallow_query_wildcard",
            b"User-agent: *\nAllow: /\nDisallow: /?*\nSitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n",
            r"Disallow: /\?\*",
        ),
        (
            "disallow_specific_bot",
            (
                b"User-agent: *\n"
                b"Allow: /\n"
                b"User-agent: Googlebot\n"
                b"Disallow: /\n"
                b"Sitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n"
            ),
            "Disallow: /",
        ),
        (
            "disallow_after_sitemap",
            b"User-agent: *\nAllow: /\nSitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\nDisallow: / # block\n",
            "Disallow: /",
        ),
        (
            "sitemap_terminates_wildcard_header_list",
            (
                b"User-agent: *\n"
                b"Sitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n"
                b"User-agent: Googlebot\n"
                b"Allow: /\n"
            ),
            "Allow: /",
        ),
        (
            "malformed_without_colon",
            (
                b"User-agent: *\n"
                b"Allow: /\n"
                b"Disallow /\n"
                b"Sitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n"
            ),
            "malformed line",
        ),
        (
            "unsupported_directive",
            (
                b"User-agent: *\n"
                b"Allow: /\n"
                b"Crawl-delay: 10\n"
                b"Sitemap: https://sentryinsight.ricomanifesto.com/sitemap.xml\n"
            ),
            "unsupported directive",
        ),
    ],
)
def test_robots_txt_validator_rejects_malformed_or_disallowing_inputs(
    tmp_path, bad_name, bad_bytes, match
):
    from scripts.build_static_artifact import _check_content_syntax

    case_root = tmp_path / f"robots_{bad_name}"
    case_root.mkdir()
    (case_root / "robots.txt").write_bytes(bad_bytes)
    with pytest.raises(StaticArtifactError, match=match):
        _check_content_syntax(
            case_root,
            [{"path": "robots.txt", "bytes": len(bad_bytes), "sha256": ""}],
        )


def test_only_verified_edition_pairs_have_a_separate_bounded_budget(
    fixture, accepted, monkeypatch
):
    from scripts.build_static_artifact import DEFAULT_LIMITS

    result = accepted
    receipt = json.loads(result.receipt_path.read_text())
    retained = sum(
        row["bytes"]
        for row in receipt["inventory"]
        if row["path"].startswith("reports/") and "T" in row["path"]
    )
    assert receipt["edition_bytes"] == retained > 0
    limits = {
        "max_file_bytes": 2 << 20,
        "max_total_bytes": result.total_bytes - retained,
        "max_edition_bytes": retained,
    }
    monkeypatch.setitem(DEFAULT_LIMITS, "max_total_bytes", limits["max_total_bytes"])
    assert (
        read_current_build(fixture.output, verify=True).inventory_digest
        == result.inventory_digest
    )
    assert fixture.build(limits=limits).inventory_digest == result.inventory_digest
    for delta in (-1, 1):
        with pytest.raises(StaticArtifactError, match="ceiling"):
            fixture.build(
                limits={
                    **limits,
                    "max_total_bytes": limits["max_total_bytes"] + delta,
                    "max_edition_bytes": retained - delta,
                }
            )
    assert _current_digest(fixture) == result.inventory_digest


@pytest.mark.parametrize("defect", ["missing", "modified", "unverified", "misnamed"])
def test_unverified_or_partial_editions_cannot_claim_extra_space(defect):
    from scripts.build_static_artifact import _verified_edition_bytes

    stem = (
        "reports/2026-12-19T092120Z"
        if defect != "misnamed"
        else "reports/2026-12-19T999999Z"
    )
    markdown, page = stem + ".md", stem + ".html"
    hashes = {markdown: "a" * 64, page: "b" * 64}
    inventory = [
        {"path": name, "sha256": digest, "bytes": 10} for name, digest in hashes.items()
    ]
    sources = {markdown: hashes[markdown]}
    if defect == "missing":
        inventory.pop()
    if defect == "modified":
        inventory[1]["sha256"] = "e" * 64
    if defect == "unverified":
        sources.clear()
    with pytest.raises(StaticArtifactError, match="edition"):
        _verified_edition_bytes(inventory, hashes, sources)
