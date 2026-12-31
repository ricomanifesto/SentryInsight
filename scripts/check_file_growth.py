#!/usr/bin/env python3
"""Advisory non-blocking reporter for non-generated files growing past 2,000 lines."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys

DEFAULT_MAX_LINES = 2000
TRACKED_EXTENSIONS = frozenset({".py", ".js", ".mjs"})
EXCLUDED_PREFIXES = ("reports/", "site/", "contracts/", "publication/")


@dataclass(frozen=True)
class FileGrowthWarning:
    path: str
    previous_lines: int
    current_lines: int
    base_ref: str
    max_lines: int

    @property
    def delta(self) -> int:
        return self.current_lines - self.previous_lines

    def format_annotation(self) -> str:
        return (
            f"::warning file={self.path},line=1,title=File size guidance::"
            f"{self.path} is {self.current_lines} lines "
            f"(+{self.delta} vs {self.base_ref}; threshold {self.max_lines}). "
            "Consider splitting responsibilities."
        )


def is_eligible_path(rel_path: str) -> bool:
    normalized = PurePosixPath(rel_path).as_posix()
    if normalized.startswith(EXCLUDED_PREFIXES):
        return False
    if normalized == "index" or normalized.startswith("index."):
        return False
    return PurePosixPath(normalized).suffix in TRACKED_EXTENSIONS


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )


def resolve_base_ref(repo_root: Path, explicit_base: str | None = None) -> str | None:
    candidates: list[str] = []
    if explicit_base:
        candidates.append(explicit_base)
    else:
        gh_base = os.environ.get("GITHUB_BASE_REF", "").strip()
        if gh_base:
            candidates.extend([f"origin/{gh_base}", gh_base])
        candidates.append("HEAD~1")
    for ref in candidates:
        probe = _git(repo_root, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if probe.returncode == 0:
            return ref
    return None


def _count_lines(text: str) -> int:
    return len(text.splitlines())


def _blob_line_count(repo_root: Path, ref: str, rel_path: str) -> int:
    result = _git(repo_root, "show", f"{ref}:{rel_path}")
    if result.returncode != 0:
        return 0
    return _count_lines(result.stdout)


def parse_name_status_z(raw: str) -> list[tuple[str, str | None, str]]:
    """Parse ``git diff --name-status -M -z`` into (status, old_path, new_path)."""
    tokens = [tok for tok in raw.split("\0") if tok != ""]
    entries: list[tuple[str, str | None, str]] = []
    index = 0
    while index < len(tokens):
        status = tokens[index]
        index += 1
        code = status[0]
        if code in {"R", "C"}:
            if index + 1 >= len(tokens):
                break
            old_path, new_path = tokens[index], tokens[index + 1]
            index += 2
            entries.append((code, old_path, new_path))
        else:
            if index >= len(tokens):
                break
            path = tokens[index]
            index += 1
            old_path = None if code == "A" else path
            entries.append((code, old_path, path))
    return entries


def collect_growth_warnings(
    repo_root: Path,
    *,
    base_ref: str | None = None,
    max_lines: int = DEFAULT_MAX_LINES,
) -> list[FileGrowthWarning]:
    resolved_base = resolve_base_ref(repo_root, base_ref)
    if resolved_base is None:
        return []
    diff = _git(repo_root, "diff", "--name-status", "-M", "-z", resolved_base)
    if diff.returncode != 0:
        return []

    warnings: list[FileGrowthWarning] = []
    for code, old_path, new_path in parse_name_status_z(diff.stdout):
        if code == "D" or not is_eligible_path(new_path):
            continue
        target = repo_root / new_path
        if not target.is_file():
            continue
        try:
            current_lines = _count_lines(
                target.read_text(encoding="utf-8", errors="replace")
            )
        except OSError:
            continue
        if current_lines <= max_lines:
            continue
        previous_lines = (
            _blob_line_count(repo_root, resolved_base, old_path)
            if old_path is not None
            else 0
        )
        if current_lines > previous_lines:
            warnings.append(
                FileGrowthWarning(
                    path=new_path,
                    previous_lines=previous_lines,
                    current_lines=current_lines,
                    base_ref=resolved_base,
                    max_lines=max_lines,
                )
            )
    return warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--base", default=None)
    parser.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES)
    args = parser.parse_args(argv)
    for warning in collect_growth_warnings(
        args.repo_root, base_ref=args.base, max_lines=args.max_lines
    ):
        print(warning.format_annotation())
    return 0


if __name__ == "__main__":
    sys.exit(main())
