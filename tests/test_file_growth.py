"""Unit tests for the advisory >2,000-LOC file-growth reporter."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

from scripts.check_file_growth import (
    collect_growth_warnings,
    is_eligible_path,
    main,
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


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        env=GIT_ENV,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "--quiet", "--initial-branch=main")


def _lines(count: int, prefix: str = "x = 1") -> str:
    return "".join(f"{prefix}  # {i}\n" for i in range(count))


def test_is_eligible_path_excludes_generated_surfaces_and_non_code():
    assert is_eligible_path("src/core/sample.py")
    assert is_eligible_path("scripts/helper.mjs")
    assert is_eligible_path("tests/browser/report.spec.js")
    assert not is_eligible_path("reports/2026-12-31.md")
    assert not is_eligible_path("reports/helper.js")
    assert not is_eligible_path("site/report.js")
    assert not is_eligible_path("index.md")
    assert not is_eligible_path("index.html")
    assert not is_eligible_path("contracts/example.py")
    assert not is_eligible_path("publication/src/index.ts")
    assert not is_eligible_path("docs/architecture.md")
    assert not is_eligible_path("package-lock.json")


def test_warns_non_blocking_when_large_file_grows_and_skips_when_shrunk(
    tmp_path: Path, capsys
):
    _init_repo(tmp_path)
    src = tmp_path / "src" / "large.py"
    src.parent.mkdir(parents=True)
    src.write_text(_lines(2005), encoding="utf-8")
    excluded = tmp_path / "site" / "generated.js"
    excluded.parent.mkdir(parents=True)
    excluded.write_text(_lines(2005, "// line"), encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "--quiet", "-m", "initial")

    # Grow both tracked files; only the non-excluded source file emits a warning.
    src.write_text(_lines(2015), encoding="utf-8")
    excluded.write_text(_lines(2050, "// line"), encoding="utf-8")

    rc = main(["--repo-root", str(tmp_path), "--base", "HEAD"])
    captured = capsys.readouterr()
    assert rc == 0
    lines = [line for line in captured.out.splitlines() if line]
    assert len(lines) == 1
    assert lines[0].startswith(
        "::warning file=src/large.py,line=1,title=File size guidance::"
    )
    assert "2015 lines (+10 vs HEAD; threshold 2000)" in lines[0]

    # Shrinking or holding steady emits no warning.
    src.write_text(_lines(2005), encoding="utf-8")
    assert collect_growth_warnings(tmp_path, base_ref="HEAD") == []
    src.write_text(_lines(2002), encoding="utf-8")
    assert collect_growth_warnings(tmp_path, base_ref="HEAD") == []


def test_rename_compares_against_old_path_line_count(tmp_path: Path):
    _init_repo(tmp_path)
    old_file = tmp_path / "src" / "old_name.py"
    old_file.parent.mkdir(parents=True)
    old_file.write_text(_lines(2010), encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "--quiet", "-m", "initial")

    # Pure rename with identical line count must NOT warn.
    new_file = tmp_path / "src" / "new_name.py"
    _git(tmp_path, "mv", "src/old_name.py", "src/new_name.py")
    assert collect_growth_warnings(tmp_path, base_ref="HEAD") == []

    # Growing after rename compares against the old file's line count (+5, not +2015).
    new_file.write_text(_lines(2015), encoding="utf-8")
    warnings = collect_growth_warnings(tmp_path, base_ref="HEAD")
    assert len(warnings) == 1
    assert warnings[0].path == "src/new_name.py"
    assert warnings[0].previous_lines == 2010
    assert warnings[0].current_lines == 2015
    assert warnings[0].delta == 5


def test_single_commit_repo_without_base_ref_exits_zero(tmp_path: Path, monkeypatch):
    _init_repo(tmp_path)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "--quiet", "-m", "only")
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    assert main(["--repo-root", str(tmp_path)]) == 0
