"""Track the source article set behind the last published report.

The analysis model runs at temperature=1, so the rendered report text
never matches byte-for-byte between runs even when the underlying
articles are unchanged. Fingerprinting the retained article evidence (rather
than the model's rendered output) lets the workflow detect "nothing new
happened" and skip the paid analysis/TTS steps entirely.
"""

import hashlib
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional

FINGERPRINT_PATH = ".sentryinsight-articles-fingerprint"
PRETRIAGE_PREFIX = "pretriage:"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def compute_articles_fingerprint(articles: List[Dict[str, Any]]) -> str:
    """Compute a stable fingerprint identifying the set of source articles."""
    identifiers = sorted(
        {
            json.dumps(
                {
                    "identity": str(
                        article.get("link") or article.get("title") or ""
                    ).strip(),
                    "content": article.get("content") or article.get("summary") or "",
                    "content_kind": article.get("content_kind", "feed"),
                    "links": sorted(article.get("source_links", [])),
                },
                sort_keys=True,
            )
            for article in articles
            if str(article.get("link") or article.get("title") or "").strip()
        }
    )
    return hashlib.sha256("\n".join(identifiers).encode("utf-8")).hexdigest()


def _read_nonempty_lines(path: str = FINGERPRINT_PATH) -> List[str]:
    fingerprint_path = Path(path)
    if not fingerprint_path.exists():
        return []
    return [
        line.strip()
        for line in fingerprint_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def read_stored_fingerprint(path: str = FINGERPRINT_PATH) -> Optional[str]:
    """Read the fingerprint recorded for the last published report, if any."""
    lines = _read_nonempty_lines(path)
    if not lines or lines[0].startswith(PRETRIAGE_PREFIX):
        return None
    return lines[0]


def read_stored_pretriage_fingerprint(path: str = FINGERPRINT_PATH) -> Optional[str]:
    """Read the optional pre-triage candidate fingerprint on line 2, if valid."""
    lines = _read_nonempty_lines(path)
    for line in lines[1:]:
        if line.startswith(PRETRIAGE_PREFIX):
            candidate = line[len(PRETRIAGE_PREFIX) :].strip()
            if _HEX64_RE.fullmatch(candidate):
                return candidate
    return None


def write_stored_fingerprint(
    fingerprint: str,
    path: str = FINGERPRINT_PATH,
    *,
    pretriage_fingerprint: str | None = None,
) -> None:
    """Persist the post-triage (and optional pre-triage) fingerprint."""
    lines = [fingerprint]
    if pretriage_fingerprint:
        lines.append(f"{PRETRIAGE_PREFIX}{pretriage_fingerprint}")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
