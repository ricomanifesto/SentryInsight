# Security Policy

## Reporting a Vulnerability

Do not report security vulnerabilities through public GitHub Issues, Discussions, pull requests, or comments.

Report vulnerabilities privately using either channel:

1. **GitHub Private Vulnerability Reporting:** Submit a private advisory via [Report a vulnerability](https://github.com/ricomanifesto/SentryInsight/security/advisories/new) on this repository's Security tab.
2. **Email:** Send a report to [security@ricomanifesto.com](mailto:security@ricomanifesto.com) with `SentryInsight security report` in the subject line. If sensitive evidence requires additional precautions, send a brief summary first to coordinate transfer.

Include the following when possible:

- The affected URL, report page, file, or commit SHA
- The affected component and runtime or browser environment
- Reproduction steps or a minimal proof of concept using a synthetic report or feed fixture
- The expected behavior and observed security impact
- Any known workarounds or mitigations

Do not include real API keys, tokens, session cookies, personal data, or credentials in your report. Use redacted placeholders or disposable synthetic values.

## Scope

This policy covers [https://sentryinsight.ricomanifesto.com/](https://sentryinsight.ricomanifesto.com/), feed ingestion and pre-generation source review, report generation and source-bound grounding checks, the report viewer and HTML/Markdown sanitizer, dated archives, and static publication tooling.

Vulnerabilities in third-party products or advisories covered by published exploitation reports are outside this scope; contact the affected vendor through its own disclosure channel.

## What to Expect

The maintainer reviews reports on a best-effort basis, determines scope, and coordinates remediation and disclosure when appropriate. Please allow reasonable time for investigation and deployment before publishing details that could put readers or live services at risk.

Security fixes are prepared against the `main` branch and rolled forward to production; fixes are not guaranteed for older commits or historical snapshots.

For reproducible non-security bugs in this repository, open an issue in [GitHub Issues](https://github.com/ricomanifesto/SentryInsight/issues).
