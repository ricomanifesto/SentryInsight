# SentryInsight

Generation failures retain bounded reasons and share a durable request-attempt
budget. See [failure receipts and recovery](FAILURE_RECOVERY.md) for retry
eligibility, privacy, retention and uncertain-request handling.

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo-lockup-dark.png">
    <img src="assets/logo-lockup-light.png" alt="SentryInsight" width="440">
  </picture>
</div>

SentryInsight reads security news and publishes a report about vulnerabilities that are being exploited or need urgent review.

**[Read the latest exploitation report](https://sentryinsight.ricomanifesto.com/)**

## What the Report Answers

- What is being exploited?
- Which products and systems are affected?
- How does the attack work?
- Which CVEs and source articles support the finding?
- What should a defender review next?

Each published report is available as a web page and Markdown file. Older reports remain in the [dated archive](https://sentryinsight.ricomanifesto.com/reports/).

Contents links and direct finding links open collapsed findings and focus their disclosure controls, including when revisiting the same finding.

**CVE reporting history.** Each finding that names a CVE says whether the archive has reported that CVE before, with a link to the earlier finding on each report date, and the archive page lists every CVE reported on more than one date alongside a 30-day summary and machine-readable [`reports/trends.json`](https://sentryinsight.ricomanifesto.com/reports/trends.json) feed. The archive keeps one report per date, the last one published that day, so counts are report dates, not runs or days of activity. Labels are compared only within one report format; dates with no report are listed as gaps; findings without a CVE are not compared. The history describes what dated reports said, not whether a vulnerability or its risk changed.

## How It Works

Trace a source through the [report architecture](docs/architecture.md) and read the [design decisions](docs/decisions.md) behind partial coverage and recovery. To report a vulnerability in SentryInsight, follow the [security policy](SECURITY.md).

Production publishing: [static release guide](publication/README.md).
Detailed grounding, source review, rollback journal, and triage rules: [grounding and triage reference](docs/grounding-and-triage.md).

1. SentryInsight reads the RSS feed from [SentryDigest](https://github.com/ricomanifesto/SentryDigest).
2. Optional article triage (`analysis.triage`) drops articles confidently classified as unrelated to vulnerability exploitation while keeping uncertain and relevant articles.
3. Pre-generation source review checks evidence ownership, holds ambiguous or invalid sources with their CVE cohorts, and builds a report from eligible inputs with LangGraph.
4. It uses OpenRouter when `OPENROUTER_API_KEY` is set (or a local OpenCode server during development), passes bounded editorial memory from earlier dated reports when eligible CVEs recur, and enforces source-bound grounding and bounded repair before promotion.
5. It writes the canonical schema-5 report to `index.md`, builds the matching static pages, and archives the previous report when the report date changes. A successful Validate run on `main` triggers Publish Production through the shared publisher.

Every current finding cites one or more SentryDigest article identities following SentryDigest's [reporting identity contract](https://github.com/ricomanifesto/SentryDigest/blob/main/contracts/README.md), keeping links stable across all three reporting projects.

Live generation selects source-owned references for Affected Versions instead of composing free-text version ranges, checks finding status and rendered claims against retained sources, orders Critical findings first, requires descriptive vulnerability headings, and discloses partial coverage in host-owned schema-5 `source_coverage` metadata. Prior-archive context is editorial memory only—never source evidence—and every factual field remains bound to the current run's supplied articles and contracts. Canonical report files, archives, generated site files, and the input fingerprint are staged and promoted together through a rollback journal; a failed validation preserves the previous report and fingerprint. See [docs/grounding-and-triage.md](docs/grounding-and-triage.md) for the complete grammar, clause classification, foreign-CVE guards, and recovery commands.

## Run It Locally

Use Python 3.11, [uv](https://docs.astral.sh/uv/), Node.js 24 with npm, Git and Bash. Run these commands from the repository root to install locked dependencies and Chromium, then validate the checked-in report without model credentials.

```bash
scripts/setup.sh
scripts/check.sh
```

### Generate a live report

Generation fetches live feeds, calls the configured model service and can replace the report files in your checkout.

For direct OpenRouter access:

```bash
export OPENROUTER_API_KEY=...
export SENTRYINSIGHT_MODEL=openrouter/nvidia/nemotron-3.5-super-vl:free
uv run python main.py
```

The default model is set in `config/config.json`; `SENTRYINSIGHT_MODEL` overrides it for one environment. `analysis.max_input_tokens` (300,000, measured with `cl100k_base`) caps the complete prompt without truncating sources; provider counts run roughly 12% above that estimate, so the cap plus the completion ceiling stays well inside the default model's 1,000,000-token context, and `analysis.max_tokens` (96,000, with one bounded recovery attempt up to the 131,072 free-route ceiling) caps completions within the three-attempt budget and bounded wall-clock timeouts. Each OpenRouter response logs one `OpenRouter usage:` summary line without prompt or response text.

### Backup model for report generation

With `SENTRYINSIGHT_FALLBACK_MODEL` blank or unset, free Super VL can switch once to `deepseek/deepseek-v4.1-flash-1214` on OpenRouter. This text-only request requires DigitalOcean, zero data retention, no data collection, low reasoning effort and no provider fallback.

The **$0.24 local cap per admitted report** covers 1,048,576 input and up to 131,072 output tokens at $0.15 and $0.60 per million respectively. Switching requires matching HTTP and provider codes of 429 or 503 and shares the three-attempt limit and deadline. The client verifies model, provider, completion, usage and cost. It never retries a paid send. Missing receipts leave charges unknown. See [recovery and manual readmission](FAILURE_RECOVERY.md).

Set the environment or workflow variable to `off` for single-model retries or name a distinct free backup such as `openrouter/z-ai/glm-5.3:free`. Explicit paid backups are rejected. Custom primaries default to single-model retries. Triage, verification, repair and local OpenCode use separate routes.

To use a local OpenCode server instead, leave `OPENROUTER_API_KEY` unset:

```bash
opencode serve --port 4096
uv run python main.py
```

Set `OPENCODE_BASE_URL` if the server is not listening on `http://127.0.0.1:4096`.

Set `LOGFIRE_TOKEN` to export bounded per-stage traces (counts, outcomes, failure codes, and triage metrics—never article text, prompts, or model output) to [Pydantic Logfire](https://logfire.pydantic.dev/docs/).

For optional article triage (`analysis.triage`), offline receipt accumulation (`scripts/accumulate_triage.py`), paired outcome comparisons (`scripts/compare_paired_outcomes.py`), nonpublishing verification (`scripts/verify_report_generation.py`), and one-run paid verification, see [docs/grounding-and-triage.md](docs/grounding-and-triage.md). For frozen-source evaluation pilots, see [evals/grounding/README.md](evals/grounding/README.md) and [evals/nemotron_verification/README.md](evals/nemotron_verification/README.md).

### Ask about past reports

`scripts/archive_questions.py` answers fixed questions from the `origin/main` history already in local clones of this repository and SentryDigest. It writes, fetches and publishes nothing, and `--json` prints every record behind an answer.

```bash
uv run python scripts/archive_questions.py early --since 2026-12-09 --digest-repo ../SentryDigest
uv run python scripts/archive_questions.py most-reported --month 2026-11 --digest-repo ../SentryDigest
uv run python scripts/archive_questions.py rose --month 2026-12 --against 2026-11 --digest-repo ../SentryDigest
uv run python scripts/archive_questions.py new --month 2026-11
uv run python scripts/archive_questions.py split --month 2026-11
```

- `early` compares, for each CVE, the date of the first published report with a finding that lists it with the date it was added to CISA's Known Exploited Vulnerabilities list, as carried in SentryDigest's signals. It counts eight outcomes, including CVEs reported the same day, reported later, never in a finding or never checked.
- `most-reported` counts the report dates that list each CVE, with the distinct SentryDigest articles naming it beside them. `rose` compares shares of report dates between two months.
- `new` lists CVEs first listed in this archive that month. `split` counts findings by severity, exploitation status and action.

`early` and `new` read every published run and refuse a shallow clone; the others read the dated reports, which keep the last report of each day. Where a count would mislead, the answer is a named limit instead: `insufficient_coverage`, `partial_month`, `report_format_changed` or `source_mix_changed`. `top-techniques` answers `no_technique_field`, because reports carry techniques only as free text.

## Agentic Evaluations

Self-contained offline task packages under `evals/tasks/` test SentryInsight's source-review cohort quarantine, exploitation-status polarity, prompt-injection resistance, and multi-day archive immutability using a zero-dependency standard-library harness (`evals/task_harness.py`). Each package declares a separate `no-network` verifier for a container runtime, and `lint` checks that declaration. The harness starts no container: it runs the package's scripts directly on your machine, so run only packages you trust.

- `evals/tasks/exploitation-grounding-cohorts/`: Verifies pre-generation CVE cohort quarantine when a sibling source has an ambiguous version claim, explicit denial (`not_observed`) versus conflicting sources (`unknown`) and speculative question headings, and untrusted RSS prompt-injection resistance.
- `evals/tasks/multi-day-cve-history/`: Two-step evaluation checking Day-1 `source_coverage` and `current-findings.json` generation, Day-2 cross-date `CVE reporting history` links, `llms.txt` epistemic consistency, and exact byte immutability of the closed Day-1 archived report.

```bash
python3 -m evals.task_harness lint evals/tasks/exploitation-grounding-cohorts
python3 -m evals.task_harness oracle evals/tasks/exploitation-grounding-cohorts --output /tmp/cohorts-trial
python3 -m evals.task_harness regrade evals/tasks/exploitation-grounding-cohorts --trial /tmp/cohorts-trial --output /tmp/cohorts-regrade
python3 -m evals.task_harness lint evals/tasks/multi-day-cve-history
python3 -m evals.task_harness oracle evals/tasks/multi-day-cve-history --output /tmp/history-trial
```

The harness also supports blind A/B preference capture (`pair`, `prefer`, `tune-rubric`) and single-lever assembly ablation checks (`ablation`). Existing frozen-source grounding pilots under `evals/grounding/` and `evals/nemotron_verification/` remain unchanged, and `evals/` is excluded from the published static site package.

## Validation

`scripts/check.sh` checks formatting, lint and types, runs Python and Node tests, validates the report, builds the public package and tests current and archived pages in Chromium. It enforces coverage thresholds for Python `src/` and the Node control plane. The existing `bash scripts/local_validation.sh` command delegates to the same script. CI runs the script's parts on separate runners at the same time and divides the Python tests between them, then checks the combined coverage.

Validation may download dependencies and tokenizer data. It skips live feeds and model requests. CI also runs `npm audit --audit-level=high`.

From the repository root, use these commands to narrow a failure.

| Command | Scope |
| --- | --- |
| `npm test` | Selected control plane tests with coverage |
| `npm run test:publication` | Publication kit and companion rules |
| `npm run test:browser` | Packaged pages in Chromium, including accessibility, responsive layouts, finding links and themes |

The Python suite runs the publication kit tests as part of the full validation command. The [full control plane suite](backend/report-control-plane/README.md) runs separately with Miniflare.

Report generation reuses Validate's result for the exact checked-out `main` commit when it has already succeeded; otherwise it runs the full gate. After generation, the new report is packaged again before browser checks and screenshots.

To build and verify the immutable static artifact for a pinned commit (store and receipts directories must be outside the repository):

```bash
uv run python scripts/build_static_artifact.py --revision "$(git rev-parse HEAD)" --output <store> --receipts <receipts-dir>
STATIC_ARTIFACT_STORE=<store> STATIC_ARTIFACT_SOURCE=. uv run python -m pytest tests/static_artifact_acceptance.py -p no:cacheprovider
STATIC_ARTIFACT_STORE=<store> npx playwright test -c playwright.artifact.config.js
```

## Publishing

- `.github/workflows/generate-report.yml` runs after a SentryDigest update, once daily as a backup, or by manual trigger. Daily scheduled backup runs execute a zero-token host preflight (`scripts/check_schedule_preflight.mjs`) against `publication-admission` and SentryDigest's live release descriptor before booting the Playwright container, skipping generation only when the current release already ended as `published`, `unchanged` or `recovered` and SentryInsight's live release was built from the checked-out commit. After a skip, the publisher still runs in resume mode for the latest release, which does not publish newer source.
- `.github/workflows/validate.yml` checks pull requests and pushes to `main`.
- `.github/workflows/publish-production.yml` runs after Validate succeeds for a push to `main`, builds the payload, commits it to `vercel-production`, and verifies the production origin ([static release guide](publication/README.md)). Manual dispatch on `main` supports publish, resume, rollback, or resolve with exact-commit validation.
- The earlier GitHub Pages workflow (`deploy-pages.yml`) is disabled and can only start after Validate succeeds.
- External workflow actions are pinned to full commit SHAs, credentials are not persisted on checkouts, and durable failure receipts are documented in [FAILURE_RECOVERY.md](FAILURE_RECOVERY.md).
- **Report history (projection and research export only):** Production generation admission, durable request/repair budgets, and static release proof stay owned by `publication/` (`generate-report.yml` and `publish-production.yml`), not by Worker queue execution. SentryInsight integrates with `backend/report-control-plane/` exclusively in projection and read-only research export mode (`src/control_plane/projection.py`, [projection contract](backend/report-control-plane/contracts/projection.md), [export contract](backend/report-control-plane/contracts/export.md)), leaving `EXECUTION_URL`/`EXECUTION_TOKEN` and `PUBLISHER_URL`/`PUBLISHER_TOKEN` unset so execute and publish routes fail closed (`503 execution_unconfigured` / `503 publisher_unconfigured`). When `CONTROL_PLANE_URL` is configured, `generate-report.yml` (`POST /v1/projections`) and `.github/workflows/record-report-history.yml` (`POST /v1/projections/publications`) optionally record finished runs and observed production releases without affecting generation outcomes or publication.

The public site package (`scripts/package_pages.py`) and static artifact builder (`scripts/build_static_artifact.py`) publish only the finished report, archive, assets, sitemap, and versioned reporting contract—excluding `docs/`, scripts, tests, and private metadata.
