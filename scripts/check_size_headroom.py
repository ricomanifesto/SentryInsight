#!/usr/bin/env python3
"""Open one GitHub issue before the published site reaches a size limit.

``measure`` runs the builder that publishing uses and records what it produced
next to the builder's own limits. ``warn`` reads that record. They are separate
so the build never runs with the token that can write issues.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.build_static_artifact import (  # noqa: E402
    DEFAULT_LIMITS,
    build_static_artifact,
)

ROOT = Path(__file__).resolve().parents[1]
WARN_PERCENT = 75
# A site that is already over a limit still has to be measured.
UNLIMITED = dict.fromkeys(DEFAULT_LIMITS, sys.maxsize)
LABELS = {
    "max_file_bytes": "Largest file",
    "max_total_bytes": "Site without retained editions",
    "max_edition_bytes": "Retained editions",
}
AUTHOR = "github-actions[bot]"
MARKER = "<!-- site-size-headroom -->"
TITLE = "The site is close to a size limit"


def measure(source: Path = ROOT) -> dict[str, object]:
    """Build the checked-out revision and return its sizes with the limits."""
    revision = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    with tempfile.TemporaryDirectory(prefix="site-size-") as workspace:
        result = build_static_artifact(
            source=source,
            revision=revision,
            output=Path(workspace) / "store",
            receipts=Path(workspace) / "receipts",
            limits=UNLIMITED,
        )
        receipt = json.loads(result.receipt_path.read_text())
    largest = max(receipt["inventory"], key=lambda entry: entry["bytes"])
    return {
        "revision": revision,
        "largest_file": largest["path"],
        "used": {
            "max_file_bytes": largest["bytes"],
            "max_total_bytes": receipt["total_bytes"] - receipt["edition_bytes"],
            "max_edition_bytes": receipt["edition_bytes"],
        },
        "limits": DEFAULT_LIMITS,
    }


def near_limits(used: Mapping[str, int], limits: Mapping[str, int]) -> list[str]:
    """Name each limit that is at least WARN_PERCENT used."""
    if used.keys() != limits.keys():
        raise ValueError("the measurement does not cover every limit")
    if min(used.values()) <= 0 or min(limits.values()) <= 0:
        raise ValueError("a size or a limit is not positive")
    return [name for name in limits if used[name] * 100 >= limits[name] * WARN_PERCENT]


def issue_body(
    record: Mapping[str, object], used: Mapping[str, int], limits: Mapping[str, int]
) -> str:
    rows = "\n".join(
        f"| {LABELS[name]} | {used[name] / 2**20:.1f} MiB | {limit / 2**20:.0f} MiB "
        f"| {used[name] * 100 // limit}% |"
        for name, limit in limits.items()
    )
    return (
        f"{MARKER}\nNew reports stop being published when a limit is reached.\n\n"
        f"| Limit | Used | Allowed | Share |\n| --- | --- | --- | --- |\n{rows}\n\n"
        f"Largest file: `{record['largest_file']}`. Measured at {record['revision']}.\n\n"
        "The limits are `DEFAULT_LIMITS` in `scripts/build_static_artifact.py`. Raise the "
        "limit or publish less per report, then close this issue. The weekly check opens a "
        "new one if a limit is still close.\n"
    )


def _gh(*args: str) -> str:
    return subprocess.run(
        ["gh", *args], check=True, stdout=subprocess.PIPE, text=True
    ).stdout


def open_warning(repository: str) -> str | None:
    """Return the address of this job's open issue, if there is one."""
    query = f"repos/{repository}/issues?state=open&creator=github-actions%5Bbot%5D&per_page=100"
    pages = json.loads(_gh("api", "--paginate", "--slurp", query))
    for issue in (issue for page in pages for issue in page):
        # Anyone can open an issue here, so only one from this job counts.
        if issue["user"]["login"] == AUTHOR and MARKER in (issue["body"] or ""):
            return str(issue["html_url"])
    return None


def warn(record: Mapping[str, object], repository: str) -> str:
    """Open the issue when a limit is close and this job has none open."""
    used, limits = record["used"], record["limits"]
    assert isinstance(used, dict) and isinstance(limits, dict)
    if not near_limits(used, limits):
        return f"Every limit is less than {WARN_PERCENT}% used."
    if address := open_warning(repository):
        return f"A limit is close. Already reported in {address}"
    body = issue_body(record, used, limits)
    return _gh(
        "issue", "create", "--repo", repository, "--title", TITLE, "--body", body
    ).strip()


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0] if __doc__ else None
    )
    parser.add_argument("action", choices=("measure", "warn"))
    parser.add_argument("record", type=Path, help="file that holds the measurement")
    args = parser.parse_args()
    if args.action == "measure":
        text = json.dumps(measure(), indent=2)
        args.record.write_text(text)
        print(text)
    else:
        print(
            warn(json.loads(args.record.read_text()), os.environ["GITHUB_REPOSITORY"])
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
