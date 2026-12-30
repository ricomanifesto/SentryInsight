# Grounding, Source Review, and Triage Reference

This document holds the detailed technical specification for SentryInsight's
source scoping, version-reference grammar, clause classification, source review
and rollback journal, and optional article triage evaluation. For an overview
and quickstart, see [README.md](../README.md); for failure receipts and retry
budgets, see [FAILURE_RECOVERY.md](../FAILURE_RECOVERY.md).

## Source Scoping and Version Reference Grammar

Analysis retains article-owned text and links, or the complete available feed
content when article extraction fails. It rejects inputs that exceed the model
budget rather than truncating source qualifications. Newly generated reports use
schema 5 and require affected versions, their evidence status, exceptions,
recommended actions, vendor links, and host-owned source coverage. Existing
schema 1–4 reports remain readable without rewriting or reclassifying their
evidence. Source review runs before a model call; ambiguous and invalid sources
remain visible in review metadata and successful reports disclose partial
coverage.

Findings represent issues rather than articles: additional reporting belongs in
the finding's Reporting field. Exact repeated entries consolidate by CVE;
combining different CVEs requires an explicitly supported exploit chain with
matching details and response. Different status, version, exception or
remediation details prevent automatic consolidation. Background-only references
do not force standalone findings, and complete source evidence remains
available.

Fresh generation checks heading CVEs against the explicit CVE IDs field before
resolving versions. Missing, repeated or contradictory identity fields block
both strict and advisory generation; historical report parsing remains
compatible.

Before publication, finding status and rendered claims are checked against the
retained sources. Conflicting evidence and ambiguous CVE attribution cannot
establish confirmed exploitation. These checks use a bounded recognition
grammar: unrecognized source phrasing can remain unknown and block publication.
A failed validation preserves the previous report and fingerprint. Passing these
checks does not establish general English comprehension or independently verify
every source claim.

### Affected-version reference protocol

Live generation selects source-owned references for Affected Versions instead of
composing version ranges. Each reference binds a complete recognized constraint,
including its qualifiers, to a source content hash and exact CVE scope. Internal
reference protocol 2 retains source-bound unresolved references under the narrow
historical eligibility below, but live source preflight holds unresolved sources
before generation. The application resolves references to the affected-version
fields introduced in schema 4 before the existing grounding and publication
checks, then packages validated live findings with schema-5 coverage; the
evaluation adapter uses the same resolver and preparation order. Both reject
blocked promotions before removing Source Attribution and normalizing the
summary, then resolve references. Free-text claims, stale or wrong-scope
references, omitted constraints, parsed contradictions and ineligible unresolved
evidence fail closed. Explicit absence is allowed only by the supplied scope
contract and is never substituted for an unsupported claim. Integer-only
affected-version assertions still require clause classification; an unrecognized
assertion cannot authorize absence or disappear behind another source
constraint. Fixed releases and severity scores do not establish affected ranges.

Schema 4 introduced three affected-version evidence states, which remain
readable in compatible report artifacts:

| Status | Meaning and rendered value |
| --- | --- |
| `supported` | Every required recognized source constraint and qualifier is retained. |
| `not_stated` | The scope permits the exact value `Not stated in supplied sources.` |
| `unresolved` | Eligible source evidence remains unclassified; the value is exactly `Unresolved from supplied sources.` |

The unresolved state is limited to findings without CVEs whose cited sources
have no recognized affected or excluded version constraints, no explicit version
list, and only unclassified numeric prose. It does not classify a number as a
campaign name or establish that versions are not applicable. Every unresolved
reference binds its source key, content hash, span hash and reason. The model
must select all offered unresolved references for its cited sources; it cannot
supply the status or turn a rejected claim into uncertainty. The grounding gate
recomputes eligibility from those sources. CVE-scoped uncertainty, contradictory
constraints, incomplete version lists, ambiguous affected-state assertions and
parser failures remain blocked, as does a mixture of known constraints and
unresolved evidence. All other detail and exploitation checks still apply.

The initial numeric-prose recognizer is deliberately narrow: a temporal clause
describing an attributed event, followed by a counted-device observation. It
does not infer prose from a verb anywhere in a paragraph. Release rows,
conditional qualifiers, structural lists and other unclassified sentence forms
stay blocked. This is a bounded evidence grammar, not general English
understanding or campaign-name recognition.

An unresolved finding in a historical report displays a review notice beside its
reporting links, and report metadata includes its count. Such reports show a
visible count notice. New live generation holds these unresolved sources for
review instead of presenting them as findings. The `current-findings.json`
schema-1 summary remains unchanged. Synthetic offline tests cover the new
contract, including the shared production/evaluation adapters; the existing
CVE-focused evaluation dataset does not measure no-CVE coverage. This
conservative protocol can still block unfamiliar source wording. It does not
change source retention, model routing, token allowances or raw diagnostic
logging.

### Scoped detail evidence, prompt structure, and diagnostics

Generation receives single and jointly attributed CVE detail scopes built by the
same source-scoping function as the publication gate, alongside complete article
text and the gate's exploitation assessment across retained sources. It must
preserve unknown, negative and conflicting assessments in badges, finding prose
and the executive summary, and must not copy unscoped version rows from
multi-CVE articles, treat fixed releases as affected releases, or infer earlier
affected ranges. Joint version attribution alone does not confirm exploitation.
The combined prompt remains subject to the input budget; sources are never
truncated to fit. Grounding failures emit bounded JSON diagnostics in the
workflow logs: a stable assertion code, affected field, finding position, CVEs,
source identities and coverage kind, and SHA-256 fingerprints of the candidate,
finding and source content. Expected/observed comparisons contain only
allowlisted exploitation states, booleans (required versus present/supported),
or bounded entry counts; unavailable comparisons are null and unrecognized
values are labeled invalid. Cited sources take priority within the diagnostic
size limit. Raw candidate text, source bodies, titles, URLs and exception
messages are excluded from those diagnostics. These fingerprints identify the
rejected inputs but do not store a replayable source snapshot.

When a heading names a CVE that its own CVE IDs field does not, or a finding
repeats that field, the diagnostic also lists the heading's CVEs and the CVEs
the check read from the field, and names how the field was written: `missing`,
`repeated`, `empty`, `text_without_ids`, `unusual_hyphen`,
`ids_on_following_lines`, `ids_with_other_text` or `ids_only`. `missing` means
the check found no such field: it is absent, renamed, indented, written with
another bullet, or directly below an empty field. This only explains the
rejection; the check and the receipt are unchanged.

The prompt separates the output template from source evidence and ends with a
single-report check. Each resolvable version scope also supplies an exact
one-line Affected Versions field and the source keys its references require.
Blocked scopes supply no field value; these hints do not authorize invention or
bypass independent reference validation. Repeated required sections reject the
whole candidate before finding rewrites in both grounding modes. The host never
chooses between competing drafts or removes repeated content. A rejected draft
may instead receive a separate, bounded repair request that names the failed
rule; a repeated section gets at most one full regeneration (see Informed repair
in [FAILURE_RECOVERY.md](../FAILURE_RECOVERY.md)). Every repaired draft passes
the full validation and grounding pipeline again. Missing or repeated version
fields and model-supplied Affected Versions Status remain blocking; only the
host derives that status.

### Prior-archive editorial context

When a dated archive directory is configured, `src/core/prior_coverage.py`
deterministically scans up to the last 30 dated `YYYY-MM-DD.md` archive files
strictly earlier than the run's cutoff date (`before_date`, defaulting to today
UTC) using `parse_report_artifact`, skipping symlinks, unparseable files, and
date-mismatched files. It matches only complete `CVE-*` identifiers present in
`plan.eligible_catalog` and records compact metadata only (`cve_id`,
`report_dates_count`, `latest_report_date`, `latest_exploitation_status`, and
sorted `reporting-<12hex>` keys from the latest earlier finding—never raw prose
or version strings).

When no eligible CVE matches an earlier report (or no archive directory is
configured), `build_exploitation_prompt` produces the exact byte-identical
stateless prompt used by frozen benchmarks and offline replays. When matches
exist, the prompt includes a bounded `BEGIN PRIOR ARCHIVE CONTEXT` ...
`END PRIOR ARCHIVE CONTEXT` JSON block with fail-closed instructions: prior
archive context is editorial memory only (for continuity in descriptions and the
Executive Summary) and is never source evidence—it cannot determine or upgrade
`Exploitation Status`, `Severity`, `Action`, `Affected Versions`, `Exceptions`,
`Recommended Actions`, `Vendor Links`, or `Reporting` keys. Triage prompt-token
estimation and `analysis.max_input_tokens` budget checks evaluate the exact same
prompt including prior archive context when present.

### Ordering, severity fill, headings, and reporting identities

New reports place all Critical findings first in Active Exploitation Details.
Within Critical findings, `active` and `observed` exploitation states (and
attested `going_wild` CVEs when `exploitation-signals-v1` context is present)
sort ahead of `potential` and `unknown` Critical findings while keeping the
original relative order within each tier and within non-Critical findings.
Before publication, the host can fill an Unknown label from unanimous explicit
severity for the exact CVE when the finding cites a supporting source. Conflicts
or ambiguous attribution remain Unknown; an all-Unknown report with critical
wording records a bounded severity advisory, not a guessed rating or an
automatic publication failure. Existing archived finding order is unchanged.

### Optional `exploitation-signals-v1` sidecar intake (`cve-signals.json`)

When `cve_signals_url` is configured (at the top level of `config/config.json`
or under `rss.cve_signals_url`), `SentryDigestFeedClient.fetch_exploitation_signals`
fetches and validates the SentryDigest `exploitation-signals-v1` JSON sidecar
(`contracts/exploitation-signals-v1.json`) using `src/core/exploitation_signals.py`.
Sidecar intake fails open (returning `None`) when unconfigured or on HTTP `404`,
and fails closed (`ExploitationSignalsError` / `ValueError`) on unsafe URLs,
response truncation (`MAX_DIGEST_BUNDLE_BYTES`), virtual-event markers, invalid
URL hashes/fragments, or schema violations.

Matching articles receive bounded `exploitation_signals` metadata without
mutating immutable `ReportingSource.content` bodies or hashes, and eligible
CVEs with matching signals include a `BEGIN EXPLOITATION SIGNALS CONTEXT` ...
`END EXPLOITATION SIGNALS CONTEXT` block in the analysis prompt (omitted
entirely when no eligible CVE matches). In `assess_exploitation` and
`validate_finding_evidence`, a CVE with an attested `going_wild` or
`confirmed_exploited` tier backed by `cisa_kev.listed` or `enisa_euvd.exploited`
permits `active` (and `observed`) status only when no source statement
explicitly denies exploitation; external signals never override negative
source evidence or invent version, exception, recommendation, link, or
reporting fields. The 7-key `current-findings.json` schema-1 contract remains
unchanged.

Reporting identities are checked against the admitted source plan before factual
validation. A single pair of inline-code backticks around an exact admitted key
is normalized without changing its identity; URLs, labels, partial keys and
unknown or quarantined sources are never substituted. Duplicate keys and missing
or repeated Reporting fields reject the whole candidate. Identity diagnostics
distinguish these categories and include the one-based finding number, without
retaining the rejected key or raw answer. The prompt repeats the complete
admitted key list after source evidence. Rejection preserves the last good
report and archive; an identity rejection never triggers a repair request.

New report publication requires descriptive vulnerability headings rather than
only CVE identifiers. Generation is instructed to name the product and flaw type
only when supported by the supplied evidence. The generator and CLI publication
gate both reject identifier-only headings, including under advisory grounding,
with `missing_descriptive_finding_title`. Historical artifact parsing remains
compatible; CVE handoff targets remain separate from descriptive heading links.
Previously copied CVE-only heading links remain aliases that reveal the renamed
finding, including when its details are collapsed.

## Clause Classification and Foreign-CVE Guards

Finding details can inherit an explicit CVE section, including nested headings;
sibling CVE sections stay separate. Unowned general text is excluded when
explicit CVE sections exist; findings covering multiple CVEs retain each
matching section. Headings guide parsing but cannot serve as factual detail
values or establish active exploitation. All retained sources naming the CVE
contribute detail evidence. Exceptions and recommendations are grounded in their
respective source roles. Every recognized recommendation must retain its
original paragraph or list-item wording, including abbreviations, wrapped lines,
nested list qualifications and internal semicolons, and cannot be omitted by
citing another source; parsed version exclusions must be preserved as complete
entries in Exceptions. Recognized multiline range qualifiers stay attached to
their version constraint. Cumulative-update lists require every listed release;
an update named only by a recommendation does not establish an affected-version
list or ground an affected-version claim.

List detection and constraint collection share complete clause classification.
Explicit affected and unaffected assertions take precedence over recommendation
context, while descriptive qualifiers remain part of the advice. After complete
clause classification, remaining affected/impacted/vulnerable/unaffected
language fails closed regardless of its verb chain. Advice and information may
end with supported prepositional descriptions such as "on affected systems";
terminal punctuation is allowed, but following details are not exempted. A
terminal advice description leaves a pending cue: following release rows
activate list validation, while unrelated content and source or section
boundaries end that context. A terminal description alone does not introduce an
empty list. Explicit affected-version and affected-release list introductions
retain their constraints, including following release lines.

CVE tags on scoped release rows are attribution metadata and do not erase
version constraints; foreign-CVE rows remain excluded. Complete parsed
constraints are compared after attribution normalization, retaining qualifiers
before or after a CVE tag, including a shared parenthesized or bracketed group.
Delimiters inside balanced qualifier groups remain part of one constraint; only
top-level delimiters separate release entries. Grouped CVE metadata is removed
as an attribution member, retaining the remaining qualifier text, connectors and
original connector spacing. Unrecognized mixed attribution fails closed. Other
unrecognized descriptive phrasing can conservatively block publication.
Recommendation/information clauses also reject structural separators left
unclassified by the clause parser; ordered statement context retains wrapped
advice without applying later advice to earlier release rows. HTML5 tree
construction through `html5lib` handles omitted end tags before article
selection and evidence extraction. HTML outer list items retain their nested
qualifications and entry boundaries, including repeated soft line breaks.
Repeated breaks outside list items retain paragraph separation.

Hidden elements such as `<script>` are left out when an article's HTML is
extracted. When the extracted text itself shows a tag that nothing closes, the
tag is removed and the text after it is kept.

### Foreign-CVE ownership guard

Version assessment also retains a separate view of evidence whose CVE ownership
is unknown, overlapping or conflicting. Recognizable version evidence in that
view blocks absence. Any unaccounted context blocks an otherwise recognized
constraint or exclusion, because a separate paragraph or peer source may qualify
it. An explicit, consistent foreign-CVE section can establish disjoint
ownership; outside such a section, only a complete simple
foreign-CVE/product/release assertion does so. A foreign identifier mentioned in
a comparison or a sentence prefix is insufficient. The complete source catalog
determines scope groups and peer sources even when a caller supplies a partial
detail-context cache. This rejection-only guard adds no new extraction rule or
unresolved eligibility, leaves no-CVE behavior unchanged, and may conservatively
block additional CVE scopes.

### Tables and complete predicates

Article tables retain row and cell boundaries in a canonical carrier inside the
hashed source body. Initially, rectangular, unmerged tables with Product, Flaw
and Status headers can establish row ownership from complete leading identifiers
in the Flaw cell. Status text and links cannot add identifiers to that identity.
An explicitly separate flaw without an identifier cannot supply a neighboring
CVE's range; blank, referential or ambiguous identities remain unowned. Merged,
nested, malformed and unrecognized tables retain their evidence without
certifying ownership. Cell-local paragraphs, lists, literal text and links
survive normalization and catalog round trips, and list/recommendation context
cannot cross cell or row boundaries. Changed source structure expires prior
source-bound version references.

Complete predicates such as "Versions before 1.3.0 are affected" and an explicit
NVD affected-range statement require a CVE section or table-row owner. Mere
presence of one CVE elsewhere in the article does not establish that ownership.
A separately typed fixed-release clause supplies information, not an affected
range. A complete assertion does not open a release list; dangling range
fragments and unconsumed follow-up restrictions remain unresolved. Unknown
suffixes, unconsumed clauses and mixed known/uncertain release evidence remain
blocked; this does not broaden unresolved-state eligibility or change the
selected grounding policy.

## Source Review and Rollback Journal

### Subject-specific CVE coverage

The prompt repeats the same subject-specific CVE checklist used by the
post-generation coverage check, with source keys identifying evidence to review.
It does not require a separate finding or citation per checklist entry,
establish active exploitation, or require every eligible article to become a
finding. Complete source bodies, background and negative evidence remain
available. The check counts identities in finding headings and CVE IDs fields; a
joint finding can cover several CVEs. Summary text, reporting URLs and
incidental mentions do not satisfy finding coverage. Missing required identities
block fresh generation and explicit expected-CVE publication checks in both
strict and advisory modes. Background-only and negated mentions do not create
these obligations. Genuine non-CVE findings and historical artifact parsing
remain supported. This checklist and coverage check do not guarantee complete
source coverage.

### Pre-generation source review and partial coverage

New generation performs source review before contacting the model or deciding
that inputs are unchanged. Every retained source is classified as eligible,
review required, or source rejected. A source with ambiguous version ownership
requires review. Contradictory or incomplete version collections remain source
failures. Sources sharing a CVE are held together, including otherwise valid
sources, so removing negative or conflicting evidence cannot change a finding's
assessment. The eligible subset must reproduce the full-catalog evidence
assessments exactly.

Before per-CVE detail and version-reference scoping runs, source review
deterministically quarantines any single source that exceeds `MAX_SOURCE_CVES`
(`64` distinct CVE identifiers, reason `source_cve_limit_exceeded`) or any
multi-CVE source (`2` or more distinct CVEs) that exceeds
`MAX_SOURCE_CONTENT_CHARS` (`65,536` characters of source content, reason
`source_content_limit_exceeded`) without truncating source text or capping
`source_links`; single-scope (`0` or `1` CVE) long articles remain governed
directly by `analysis.max_input_tokens`. Each bulk-quarantined source retains
its full metadata row and
emits a single blocked scope entry (`source_rejected`, disclosed as **Rejected
by source validation** in host-owned coverage) rather than expanding thousands
of per-CVE scopes, keeping review packets within the 1 MiB canonical-JSON bound
and preventing oversized vulnerability rollups or raw feed dumps from exhausting
the prompt budget. Under strict source review (`policy_version = 1`),
bulk-quarantined sources remain part of full transitive shared-CVE cohort
closure so peers sharing any CVE are held or rejected together. Under legacy
advisory grounding (`policy_version = 2`), each bulk-quarantined source forms an
isolated singleton cohort so focused peer advisories remain eligible while
non-bulk peers still close shared-CVE cohorts among themselves, and soft
version-evidence holds (`SOFT_REASONS`) are admitted as `eligible` while
`version_collection_error` and `empty_version_list` remain `source_rejected`.
Under advisory grounding policy 3 (`ADVISORY_V3_POLICY_VERSION = 3`),
`version_collection_error` and `empty_version_list`
(`ADVISORY_VERSION_SOFT_REASONS`) are also held as `eligible` (and render as
`Unresolved from supplied sources.` with `Affected Versions Status: unresolved`
during report resolution) so vendor version-table parse errors do not reject
entire active-exploitation CVE cohorts; `contradictory_version_constraints`,
`unresolved_scope_not_eligible`, and `BULK_QUARANTINE_REASONS` remain
`source_rejected`. Under current advisory grounding
(`ADVISORY_POLICY_VERSION = 4`), multi-CVE bridge sources (`2` or more distinct
CVEs) that span both a hard-rejected CVE scope and a clean CVE scope are
iteratively quarantined before final scoping into isolated blocked scopes
(`cves: []`, `source_keys: [key]`, `state: "blocked"`) so roundup articles do
not contaminate clean peer sources on unrelated CVEs; single-CVE contradictory
cohorts remain `source_rejected`. Archived packets planned under
`policy_version` 1, 2, or 3 replay and validate under their recorded policy
version unchanged; 30-day cross-report connections likewise use only explicit
`metadata_cves` for bulk-quarantined rows instead of their unanalyzed
catalog-body CVE lists.

Only eligible sources enter the model prompt. Every generated finding must pass
all existing reference, grounding, content, and artifact checks. A finding that
fails a repairable rule gets up to three informed repair requests, each carrying
only the sources it already cited. If it still fails, it is omitted: the
generation receipt and host-owned source coverage disclose the omission, and
sources cited only by omitted findings are labelled **not represented**. The
report publishes only while at least `analysis.min_findings` (default 1)
findings remain. Identity, integrity and site-safety failures always reject the
whole candidate. If all sources are held, no model is called and the last-good
report and fingerprint stay in place. A valid partial report records every
retained source, including eligible sources the model did not cite. Those
uncited sources are labelled **not represented**, not resolved or irrelevant.

Live reports use schema 5 with host-owned `source_coverage` metadata, a
coverage notice in the closing About this report section, and a source
disposition table. When `exploitation-signals-v1` reports an active CVE
(`going_wild`, `confirmed_exploited`, or `cisa_kev_listed`) that appeared in at
least one input source for the run but is absent from validated findings,
`source_coverage` records an optional `unrepresented_active_cves` list (bound
into `coverage_id`) and renders a deterministic, host-owned disclosure in the
coverage notice, Markdown footer, and HTML coverage section without model prose
or affected-version claims. Review rows are not findings and do not contribute to finding
or CVE counts. Historical schemas 1–4 remain readable; their existing
unresolved-version state has not been broadened. The finding-only
`current-findings.json` contract remains schema 1. Static parsing verifies
coverage structure and digests; it cannot re-establish source semantics without
the original source bodies. This coverage is not a complete advisory.

Immutable review packets live in `.sentryinsight-review/<plan_id>.json` with
mode 0600. They contain source identity, titles, URLs, source-content hashes,
evidence decision hashes, CVE cohorts, fixed reason codes, and dispositions.
They contain no source bodies or model responses. Local packets remain until
explicitly cleaned up. CI exports only strictly validated metadata, including a
terminal outcome receipt, and requires a valid review-artifact link before
committing a new report. CI artifacts are retained for **90 days**; expiry does
not mean a review item was resolved. Coverage of successful reports also remains
in the dated report history. There is no automatic review approval command.

Offline tools (none contacts a model):

```bash
# Input is a complete JSON array of normalized article objects. A record whose
# content_kind is article holds extracted text; other content is parsed as HTML.
python scripts/review_sources.py preflight articles.json --root /path/to/review
python scripts/review_sources.py inspect /path/to/review/.sentryinsight-review/PLAN_ID.json
python scripts/review_sources.py package --root /path/to/review --output /path/to/new-package
```

### Staged promotion and rollback journal

Canonical report files, archives, generated site files, and the input
fingerprint are staged and promoted together using a rollback journal. A
pre-commit copy failure restores the prior files. If restoration fails or an
intervening edit is detected, the journal blocks further generation and
preserves the available recovery material. Do not delete it. After all verified
copies and directory syncs succeed, an atomic journal rename records the local
commit point. A cleanup failure after that point keeps the valid new report and
a completed manifest; it blocks the next generation until cleanup succeeds.
Recovery verifies hashes and refuses to overwrite intervening edits or
deletions:

```bash
python scripts/review_sources.py recover --root /path/to/report
```

Recovery restores a pending promotion or finishes cleanup of an already
committed or restored promotion. It does not publish to GitHub. If CI
review-artifact upload fails, commit/push is blocked: the disposable runner may
contain a validated new local report while the public last-good report remains
unchanged.

Model-backed evaluation retains its full-case denominator. Any held or rejected
source causes an explicit `SourceReviewRequired` abstention before a provider
request is reserved. All-eligible cases pass the same whole-candidate gate as
production. Existing historical fixture grading remains full-case grading; these
abstentions do not measure the quality of partial reports.

### Nonpublishing generation verification

`scripts/verify_report_generation.py` accepts a normalized public-article JSON
list and performs source preflight offline by default. It does not fetch a feed,
load `.env`, configure tracing, change the generation schedule, or write a
report.

```bash
python scripts/verify_report_generation.py public-articles.json
# Only after the exact input and provider use are approved:
python scripts/verify_report_generation.py public-articles.json --run
```

The explicit run uses the same report prompt and strict whole-candidate
validators with the configured Nemotron 3 Ultra free model, a 200,000-token
input estimate and 32,000-output allowance. It requires `OPENROUTER_API_KEY`,
permits at most one request, disables retries and provider fallbacks, and
enforces zero price ceilings. It rejects missing/mismatched model identity or
incomplete output. Only eligible sources are sent; the full source plan still
binds the validation and coverage result. Answers remain in memory. Temporary
source-review metadata is removed on ordinary exit; stdout contains only bounded
validation, usage and fingerprint metadata. No raw answers, publication
artifacts, Git state or production admission records are exported. A passing
result is an automated screen, not human review or production readiness.
Provider data-use terms still apply; free pricing does not establish privacy or
production-use permission.

Validation failures include an allowlisted stage and error codes, with a bounded
field/finding location when available. Unknown failures use fixed categories;
exception messages and answer/source text are never included. This diagnostic
does not change acceptance rules or reconstruct a previously discarded answer.

The production OpenRouter client applies the same zero-price/no-fallback policy
for free routes and records the validated requested/resolved model identities in
its metadata log. Its existing maximum of three transient-error attempts is
unchanged. The separate verification command restricts that limit to one. For a
fixed synthetic trial through Actions without publishing a report, see
[the one-request verification guide](../evals/nemotron_verification/README.md).

## Article Triage Accumulator and Paired Evaluation

### Optional article triage

`analysis.triage` can ask a non-generative decision model (`typesafe/jev-1.13`
through OpenRouter's decisions endpoint) whether each article discusses a
specific vulnerability's exploitation state before source review. An absent
`analysis.triage` block or `mode` key means `off`: no decision client is
constructed, no triage receipt is written and generation is unchanged. The
committed production configuration (`config/config.json`) sets `mode` to
`enabled`.

| Mode | Behavior |
| --- | --- |
| `off` | No decision call. Every eligible article enters source review, as before. |
| `shadow` | Decide and record per article; keep every article. Records are counterfactual selections. |
| `enabled` | Drop only articles confidently labeled `not_exploitation`; keep everything else. |

The rubric selects on whether a specific vulnerability's exploitation state is
discussed, including explicit denial, never on whether it is exploited. Each
question reads the title, the first 1,500 characters of article text and the CVE
identifiers found anywhere in the article. A complete valid result keeps every
`insufficient_evidence` decision and every decision whose chosen label is below
`min_probability` (default 0.95), including when every article is uncertain. Any
configuration, key, timeout, transport, limit or response failure keeps the
complete article set (`legacy_full`) and never fails the run. Decision calls are
bounded (12 articles and 24,000 bytes per request, three in flight, 128 KiB
response cap, `timeout_seconds` default 8, no retries) and do not consume the
report request's attempt budget. Because triage runs before source review, the
review packet, plan identity and unchanged-feed skip describe the triaged set.

Shadow and enabled modes make paid decision calls even when the report route is
free. Each run writes a triage receipt to `SENTRYINSIGHT_TRIAGE_RECEIPT`
(default `.sentryinsight-triage.json`) and logs it. The receipt holds positions,
URL SHA-256 hashes, raw labels, probabilities, confidence and dispositions, plus
provider-reported input tokens and cost, which stay `null` when the provider
omits them. It also records the estimated prompt tokens for the full and the
triaged set (using the same prompt builder and prior-archive context as
generation), so shadow runs measure the prompt reduction with no extra model
call. It never holds article titles, text, URLs or provider messages. The report
workflow retains it with the seven-day generation diagnostics. Set `mode` to
`shadow` (decide and record, drop nothing) or `off` to roll back.

### Offline triage accumulation (`scripts/accumulate_triage.py`)

`scripts/accumulate_triage.py` folds exported triage receipts offline into a
ledger of counts and URL hashes keyed by unique article hash across runs;
`legacy_full` runs add no decisions and re-folding a run is a no-op. It joins
the ledger with the hashes of published Reporting links from `index.md` and
`reports/` (receipts hash the raw feed link and reports publish its normalized
form, so only canonical links match) and reports Hoeffding bounds on the
would-drop rate and the cited-miss rate. Given a caller-supplied plan of
tolerances, `delta` and checkpoints, it returns `continue`, `stop_sufficient` or
`stop_violation` under a union bound that splits `delta` across the checkpoints
and both rates; without a plan it reports half-widths only. With `--ledger`, the
plan and each checkpoint's observation are stored when first reached, so later
updates cannot change the plan or re-evaluate a reached checkpoint. It reads no
configuration and makes no network or model calls.

### Paired outcome comparison (`scripts/compare_paired_outcomes.py`)

`scripts/compare_paired_outcomes.py` compares report validity between two arms
run on the same frozen feeds, such as triage off and enabled. The arms share
their inputs, so marginal validity rates are not independent samples. It counts
the feeds whose outcome changed between arms, applies the exact two-sided sign
test to those discordant pairs, and tallies failure codes per arm. It reports
`no_evidence_of_difference` unless the test clears `--alpha`. It prints counts
and codes only.

### One-run paid verification

The normal model configuration remains unchanged. An explicitly approved manual
main-branch run may select `paid_verification` and supply bounded
`billing_evidence` JSON. This consumes the fixed Kimi K3.1 Pro/Moonshot profile
once. Scheduled runs, other refs, reruns and readmission cannot activate it. The
profile permits at most three physical report attempts and 64 no-retry TypeSafe
triage requests, with provider allowlists, disabled provider fallback and zero
per-request fee ceilings.

Before triage, read-only preflight binds the existing CI credential to the
checked key and workspace and verifies current provider rates and context
limits. One atomic admission-ledger operation consumes the profile and reserves
**$7.956100**, rounded upward from three full report contexts plus 64 full
triage contexts. This fits the **$8 total** bound without assuming cache
savings. Report attempts use the existing durable request budget; triage batches
require unique durable claims. Budget errors abort instead of entering the
ordinary full-source triage fallback. All reservations remain held until
explicit reconciliation, including missing or uncertain usage receipts. There
are no automatic refunds or second workflow runs.

The operator must first establish current Moonshot/TypeSafe BYOK absence and a
complete conservative bound for the November period's actual and other held
liabilities, covering relevant keys, historical BYOK bills and triage. OpenRouter
credit usage alone cannot establish external BYOK charges. Existing unresolved
reservations are added separately and remain intact under the $20 period
ceiling. The attestation fields are:

| Field | Required value |
| --- | --- |
| `billing` | `credits-no-applicable-byok` |
| `coverage` | `all-applicable-ci-keys` |
| `periodStart`, `periodEnd` | Fixed profile period, November 1–December 1, 2026, in UTC |
| `actualMicrousd` | Conservative integer upper bound for all applicable actual/other liabilities; include settled charges and exclude only the unresolved reservations added separately |
| `checkedAt` | Actual UTC time the billing evidence was checked |
| `scopeSha256` | SHA-256 of `workspace:` followed by the actual workspace ID |
| `keySha256` | SHA-256 of the existing API key, matching the checked key identifier |

Supply hashes and conservative bounds, with no credentials, raw account data or
screenshots. The exact attestation digest is bound to the reservation. Freshness
is rechecked inside the atomic operation and before later claims: authorization
expires after one hour or at period end, whichever comes first. Missing, changed
or incomplete evidence fails closed. This route changes only the current
process's model selection; it does not alter defaults, key limits, billing
settings or any report identity, evidence or publication check.
