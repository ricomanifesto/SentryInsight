# How a source becomes a finding

Start with the [current report](../index.md). Each finding links to its
supporting articles. The coverage table also accounts for retained sources
that never became findings. To investigate a missing CVE, check that table
before searching the [findings export](../current-findings.json).

## Review the inputs

[The entry point](../main.py) loads [configuration](../config/config.json).
The [LangGraph workflow](../src/core/workflow.py) fetches and enriches feed
items, filters candidates and applies optional article triage.
[Source review](../src/core/source_review.py) groups related evidence,
identifies which sources can support claims and records a review packet.
Only eligible sources enter the reporting catalog.

| Workflow outcome | What to check |
| --- | --- |
| `completed_unchanged` | A candidate fingerprint matched before triage or the resulting review plan matched before analysis. |
| `review_required` | No source in the review plan was eligible for analysis. Inspect the packet locally. |
| `completed_with_review` | A report passed with review items. Read its coverage notice alongside the findings. |

## Validate the draft

Before promotion, the workflow reconstructs the review plan from this run's
articles and compares it with the plan used for analysis. A mismatch stops
the update. [Prior reports](../src/core/prior_coverage.py) can inform wording.
Each claim still needs support from the current sources.

[Repair](../src/core/report_repair.py) can retry eligible drafts within the
request budget. The [grounding rules](grounding-and-triage.md) distinguish
advisories from errors that reject the whole candidate. The application
records coverage and checks the remaining finding count.
[The parser](../src/core/report_artifact.py) reads the resulting Markdown.
Rechecking a claim against its source requires the original article body.

## Promote locally and release

The workflow stages `index.md`, [dated reports](../reports/), the rendered
site and the input fingerprint together. The [journal](../src/core/publication_transaction.py)
protects the existing files during replacement. See the [decision record](decisions.md)
for recovery considerations and [failure receipts](../FAILURE_RECOVERY.md)
for generation retry limits.

[The packager](../scripts/package_pages.py) rebuilds a public directory from
report sources, templates, assets and the reporting identity contract.
Review packets and the local journal stay outside that directory.
[Validate](../.github/workflows/validate.yml) checks the source revision.
[Publish Production](../.github/workflows/publish-production.yml) handles release
and origin verification. The optional [history projection](../src/control_plane/projection.py)
records outcomes independently of these checks.
[Site Size](../.github/workflows/site-size.yml) builds the committed site every
Monday. It opens one GitHub issue when the site, its retained editions or its
largest file has used 75% of a limit in
[the static builder](../scripts/build_static_artifact.py). Publishing stops at 100%.
