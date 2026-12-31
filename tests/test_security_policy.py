"""Contract tests for the repository SECURITY.md vulnerability disclosure policy."""

from __future__ import annotations

from pathlib import Path
import re

import pytest

ROOT = Path(__file__).resolve().parents[1]
SECURITY_MD = ROOT / "SECURITY.md"

REQUIRED_HEADINGS = (
    "# Security Policy",
    "## Reporting a Vulnerability",
    "## Scope",
    "## What to Expect",
)

REQUIRED_MARKERS = (
    "Do not report security vulnerabilities through public GitHub Issues, "
    "Discussions, pull requests, or comments.",
    "https://github.com/ricomanifesto/SentryInsight/security/advisories/new",
    "mailto:security@ricomanifesto.com",
    "SentryInsight security report",
    "Do not include real API keys, tokens, session cookies, personal data, "
    "or credentials in your report.",
    "https://sentryinsight.ricomanifesto.com/",
    "https://github.com/ricomanifesto/SentryInsight/issues",
)

FORBIDDEN_SUBSTRINGS = (
    "@gmail.com",
    "/discussions",
)

ALLOWED_RICOMANIFESTO_HOSTS = frozenset(
    {
        "sentryinsight.ricomanifesto.com",
        "ricomanifesto.com",
    }
)
ALLOWED_EMAILS = frozenset({"security@ricomanifesto.com"})
ALLOWED_GITHUB_PREFIX = "https://github.com/ricomanifesto/SentryInsight/"

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
RICOMANIFESTO_HOST_RE = re.compile(r"[a-z0-9.-]*ricomanifesto\.com", re.IGNORECASE)
GITHUB_URL_RE = re.compile(r"https://github\.com/[^\s)\]>]+")


def _section_body(policy: str, heading: str) -> str:
    pattern = rf"(?m)^{re.escape(heading)}\n(.*?)(?=^## |\Z)"
    match = re.search(pattern, policy, re.DOTALL)
    assert match is not None, f"Missing section: {heading}"
    return match.group(1)


def validate_security_policy(policy: str) -> None:
    lines = policy.splitlines()
    for heading in REQUIRED_HEADINGS:
        assert heading in lines, f"Missing heading: {heading}"

    for marker in REQUIRED_MARKERS:
        assert marker in policy, f"Missing required policy text: {marker}"

    lowered = policy.lower()
    for forbidden in FORBIDDEN_SUBSTRINGS:
        assert forbidden not in lowered, f"Forbidden token present: {forbidden}"

    emails = {match.lower() for match in EMAIL_RE.findall(policy)}
    assert emails == ALLOWED_EMAILS, f"Unexpected email addresses: {sorted(emails)}"

    hosts = {match.lower() for match in RICOMANIFESTO_HOST_RE.findall(policy)}
    unexpected_hosts = hosts - ALLOWED_RICOMANIFESTO_HOSTS
    assert (
        not unexpected_hosts
    ), f"Unexpected ricomanifesto.com hostnames: {sorted(unexpected_hosts)}"

    github_urls = GITHUB_URL_RE.findall(policy)
    assert github_urls, "Expected GitHub repository links in SECURITY.md"
    for url in github_urls:
        assert url.startswith(
            ALLOWED_GITHUB_PREFIX
        ), f"Unexpected GitHub URL outside repository scope: {url}"

    scope_section = _section_body(policy, "## Scope").lower()
    assert "third-party" in scope_section, "Scope must address third-party products"
    assert (
        "outside this scope" in scope_section
    ), "Scope must mark third-party products as outside this scope"
    assert (
        "vendor" in scope_section
    ), "Scope must direct third-party reports to the affected vendor"


def test_security_policy_meets_disclosure_contract() -> None:
    policy = SECURITY_MD.read_text(encoding="utf-8")
    validate_security_policy(policy)


@pytest.mark.parametrize(
    ("target", "replacement", "expected_error"),
    [
        ("# Security Policy", "# Report a security issue", "Missing heading"),
        ("## Reporting a Vulnerability", "## Reporting", "Missing heading"),
        ("## Scope", "## Covered Systems", "Missing heading"),
        ("## What to Expect", "## Response", "Missing heading"),
        (
            "https://github.com/ricomanifesto/SentryInsight/security/advisories/new",
            "https://github.com/ricomanifesto/SentryInsight/security",
            "advisories/new",
        ),
        (
            "mailto:security@ricomanifesto.com",
            "mailto:security@example.invalid",
            "mailto:security@ricomanifesto.com",
        ),
        (
            "https://github.com/ricomanifesto/SentryInsight/issues",
            "https://github.com/ricomanifesto/SentryInsight/pulls",
            "/issues",
        ),
        ("outside this scope", "in scope", "outside this scope"),
    ],
)
def test_validate_security_policy_rejects_missing_requirements(
    target: str, replacement: str, expected_error: str
) -> None:
    policy = SECURITY_MD.read_text(encoding="utf-8")
    assert target in policy
    mutated = policy.replace(target, replacement, 1)
    with pytest.raises(AssertionError, match=re.escape(expected_error)):
        validate_security_policy(mutated)


@pytest.mark.parametrize(
    ("extra_line", "expected_error"),
    [
        ("Backup contact: maintainer@gmail.com\n", "@gmail.com"),
        (
            "Forum: https://github.com/ricomanifesto/SentryInsight/discussions\n",
            "/discussions",
        ),
        ("Alt contact: ops@example.invalid\n", "Unexpected email addresses"),
        (
            "Other host: https://other.ricomanifesto.com/\n",
            "Unexpected ricomanifesto.com hostnames",
        ),
        (
            "External repo: https://github.com/example/other-repo/issues\n",
            "Unexpected GitHub URL outside repository scope",
        ),
    ],
)
def test_validate_security_policy_rejects_forbidden_or_out_of_allowlist_entries(
    extra_line: str, expected_error: str
) -> None:
    policy = SECURITY_MD.read_text(encoding="utf-8")
    with pytest.raises(AssertionError, match=re.escape(expected_error)):
        validate_security_policy(policy + "\n" + extra_line)
