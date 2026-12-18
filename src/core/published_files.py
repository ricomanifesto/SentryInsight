"""Read committed files from a local git repository without changing it.

Nothing is fetched, checked out or written.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


class ArchiveRecordError(ValueError):
    """Raised when published history cannot support an answer."""


@dataclass(frozen=True)
class PublishedVersion:
    """One committed version of a published file."""

    commit: str
    published_at: datetime
    text: str


def _git_environment() -> dict[str, str]:
    # Inherited GIT_* values could point at another repository. A missing
    # object must be an error, never a reason for git to contact a remote.
    inherited = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return {**inherited, "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0"}


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=_git_environment(),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ArchiveRecordError(f"git could not read {repo}: {result.stderr.strip()}")
    return result.stdout.strip()


def _file_texts(repo: Path, files: Iterable[tuple[str, str]]) -> Iterator[str | None]:
    """Yield the text of each (commit, path), or None where the path is absent."""
    with subprocess.Popen(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        env=_git_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as reader:
        assert reader.stdin is not None and reader.stdout is not None
        for commit, path in files:
            reader.stdin.write(f"{commit}:{path}\n".encode())
            reader.stdin.flush()
            header = reader.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                if _git(repo, "ls-tree", commit, "--", path):
                    raise ArchiveRecordError(
                        f"{repo} does not hold {path} at {commit} locally"
                    )
                yield None
                continue
            content = reader.stdout.read(int(header[2]))
            reader.stdout.read(1)
            yield content.decode("utf-8", errors="replace")


def resolve_commit(repo: Path, ref: str) -> str:
    """Resolve a ref that is already local."""
    return _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")


def resolve_history(repo: Path, ref: str) -> str:
    """Resolve a ref whose whole history is needed, refusing a shallow clone."""
    if _git(repo, "rev-parse", "--is-shallow-repository") != "false":
        raise ArchiveRecordError(
            f"{repo} is a shallow clone, so first dates would be wrong"
        )
    return resolve_commit(repo, ref)


def published_versions(
    repo: Path, commit: str, path: str
) -> Iterator[PublishedVersion]:
    """Yield each version of ``path`` the branch held, oldest first.

    Only first parents count: a version on a side branch was never published.
    The commit time is the publication time. Unlike a timestamp inside the
    file, it stays correct when a later edit adds a CVE to an existing report.
    """
    listing = _git(
        repo,
        "rev-list",
        "--first-parent",
        "--reverse",
        "--timestamp",
        commit,
        "--",
        path,
    )
    versions = [line.split() for line in listing.splitlines()]
    texts = _file_texts(repo, ((version, path) for _, version in versions))
    for (timestamp, version), text in zip(versions, texts):
        if text is not None:  # None means this commit deleted the file.
            published_at = datetime.fromtimestamp(int(timestamp), timezone.utc)
            yield PublishedVersion(version, published_at, text)


def list_files(repo: Path, commit: str, directory: str) -> list[str]:
    """List every file below ``directory`` at one commit."""
    listing = _git(
        repo, "ls-tree", "-r", "--name-only", "--full-tree", commit, "--", directory
    )
    return listing.splitlines()


def read_files(
    repo: Path, commit: str, paths: Iterable[str]
) -> Iterator[tuple[str, str]]:
    """Yield (path, text) for each path that exists at one commit."""
    wanted = list(paths)
    for path, text in zip(
        wanted, _file_texts(repo, ((commit, path) for path in wanted))
    ):
        if text is not None:
            yield path, text
