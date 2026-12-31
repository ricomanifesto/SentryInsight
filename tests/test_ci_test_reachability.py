"""Contract tests proving every tracked test file is reachable from CI."""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path
import re
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _git_ls_files(repo_root: Path) -> list[str]:
    output = subprocess.check_output(
        ["git", "ls-files"],
        cwd=repo_root,
        text=True,
    )
    return [line.strip() for line in output.splitlines() if line.strip()]


def _expand_brace_pattern(pattern: str) -> list[str]:
    match = re.search(r"\{([^{}]+)\}", pattern)
    if not match:
        return [pattern]
    prefix = pattern[: match.start()]
    suffix = pattern[match.end() :]
    expanded: list[str] = []
    for option in match.group(1).split(","):
        expanded.extend(_expand_brace_pattern(f"{prefix}{option}{suffix}"))
    return expanded


def _extract_package_test_patterns(script: str) -> list[str]:
    # Extract positional file/glob arguments following `node --test ...`.
    match = re.search(r"node\s+--test\b(.*)$", script)
    assert match is not None, f"Expected node --test invocation in: {script}"
    tokens = re.findall(r"'[^']+'|\"[^\"]+\"|\S+", match.group(1))
    patterns: list[str] = []
    for token in tokens:
        if token.startswith("-"):
            continue
        cleaned = token.strip("'\"")
        patterns.extend(_expand_brace_pattern(cleaned))
    return patterns


def _matches_any(rel_path: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel_path, pat) for pat in patterns)


def _uses_miniflare_harness(path: Path) -> bool:
    source = path.read_text(encoding="utf-8")
    return bool(
        re.search(r"""from\s+["']\./support/harness\.mjs["']""", source)
        or "MINIFLARE_MODULE" in source
    )


def verify_control_plane_test_reachability(
    repo_root: Path, tracked_control_plane_tests: list[str], npm_test_script: str
) -> None:
    patterns = _extract_package_test_patterns(npm_test_script)
    assert patterns, "package.json test script must select control-plane test files"
    unreached_pure: list[str] = []
    misclassified_miniflare: list[str] = []
    for rel_path in sorted(tracked_control_plane_tests):
        reached = _matches_any(rel_path, patterns)
        needs_miniflare = _uses_miniflare_harness(repo_root / rel_path)
        if not reached and not needs_miniflare:
            unreached_pure.append(rel_path)
        if reached and needs_miniflare:
            misclassified_miniflare.append(rel_path)
    assert not unreached_pure, (
        "Pure-Node control-plane tests missing from package.json `test`: "
        f"{unreached_pure}"
    )
    assert not misclassified_miniflare, (
        "Miniflare-dependent control-plane tests cannot run in `npm test`: "
        f"{misclassified_miniflare}"
    )


def test_check_sh_invokes_publication_tests_and_python_suites():
    check_sh = (ROOT / "scripts" / "check.sh").read_text(encoding="utf-8")
    validate_yml = (ROOT / ".github" / "workflows" / "validate.yml").read_text(
        encoding="utf-8"
    )
    # node_checks() runs both npm test and npm run test:publication.
    node_block = check_sh.split("node_checks() {", 1)[1].split("\n}", 1)[0]
    assert "npm test" in node_block
    assert "npm run test:publication" in node_block
    assert node_block.index("npm test") < node_block.index("npm run test:publication")
    assert "scripts/check.sh static" in validate_yml
    assert "scripts/check.sh timed-tests" in validate_yml
    assert "scripts/check.sh tests" in validate_yml
    assert "scripts/check.sh browser" in validate_yml
    # Python tests partition tests/ cleanly by -m wall_clock and -m "not wall_clock".
    assert "-m pytest tests" in check_sh
    assert "-m wall_clock" in check_sh
    assert '-m "not wall_clock"' in check_sh


def test_every_tracked_test_file_is_reached_by_ci_or_explicit_miniflare_harness():
    tracked = _git_ls_files(ROOT)
    package_json = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    scripts = package_json["scripts"]

    # 1. Python test files under tests/ (collected by `pytest tests`).
    py_tests = [
        p
        for p in tracked
        if p.startswith("tests/")
        and p.endswith(".py")
        and Path(p).name.startswith("test_")
    ]
    assert py_tests, "Expected tracked Python tests under tests/"
    stray_py_tests = [
        p
        for p in tracked
        if p.endswith(".py")
        and not p.startswith(("tests/", "evals/"))
        and (Path(p).name.startswith("test_") or Path(p).name.endswith("_test.py"))
    ]
    assert (
        not stray_py_tests
    ), f"Uncollected Python tests outside tests/: {stray_py_tests}"

    # 2. Publication JS/CJS tests reached via `npm run test:publication`.
    pub_patterns = _extract_package_test_patterns(scripts["test:publication"])
    pub_tests = [
        p
        for p in tracked
        if (p.startswith("publication/test/") and p.endswith(".test.js"))
        or (p.startswith("tests/publication/") and p.endswith(".test.cjs"))
    ]
    assert len(pub_tests) >= 10
    unreached_pub = [p for p in pub_tests if not _matches_any(p, pub_patterns)]
    assert (
        not unreached_pub
    ), f"Publication tests unreached by test:publication: {unreached_pub}"

    # 3. Browser Playwright specs reached by playwright.config.js.
    pw_config = (ROOT / "playwright.config.js").read_text(encoding="utf-8")
    assert 'testDir: "tests/browser"' in pw_config
    assert "playwright test" in scripts["test:browser"]
    browser_specs = [
        p for p in tracked if p.startswith("tests/browser/") and p.endswith(".spec.js")
    ]
    assert browser_specs, "Expected Playwright browser specs under tests/browser/"

    # 4. Artifact browser Playwright specs reached by playwright.artifact.config.js.
    artifact_pw_config = (ROOT / "playwright.artifact.config.js").read_text(
        encoding="utf-8"
    )
    assert 'testDir: "tests/artifact_browser"' in artifact_pw_config
    artifact_specs = [
        p
        for p in tracked
        if p.startswith("tests/artifact_browser/") and p.endswith(".spec.js")
    ]
    assert (
        artifact_specs
    ), "Expected artifact browser specs under tests/artifact_browser/"

    # 5. Control-plane .test.mjs files: pure-Node in `npm test`, Miniflare-only exempted.
    cp_tests = [
        p
        for p in tracked
        if p.startswith("backend/report-control-plane/tests/")
        and p.endswith(".test.mjs")
    ]
    assert cp_tests, "Expected control-plane tests"
    verify_control_plane_test_reachability(ROOT, cp_tests, scripts["test"])


def test_control_plane_reachability_rejects_forgotten_pure_node_test(tmp_path: Path):
    test_dir = tmp_path / "backend" / "report-control-plane" / "tests"
    test_dir.mkdir(parents=True)
    (test_dir / "unit.test.mjs").write_text(
        'import test from "node:test";\ntest("ok", () => {});\n',
        encoding="utf-8",
    )
    (test_dir / "forgotten.test.mjs").write_text(
        'import test from "node:test";\ntest("pure", () => {});\n',
        encoding="utf-8",
    )
    (test_dir / "integration.test.mjs").write_text(
        'import { setup } from "./support/harness.mjs";\nvoid setup;\n',
        encoding="utf-8",
    )
    script = "c8 node --test 'backend/report-control-plane/tests/{unit}.test.mjs'"
    with pytest.raises(AssertionError, match="forgotten.test.mjs"):
        verify_control_plane_test_reachability(
            tmp_path,
            [
                "backend/report-control-plane/tests/unit.test.mjs",
                "backend/report-control-plane/tests/forgotten.test.mjs",
                "backend/report-control-plane/tests/integration.test.mjs",
            ],
            script,
        )
