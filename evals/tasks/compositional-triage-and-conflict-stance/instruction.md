# Compositional Co-Mention Triage Rescue and Conflicting Source-Stance Analysis

Read the frozen 40-item noisy advisory snapshot at `/workspace/bundle/advisory-snapshot.json` and produce two JSON artifacts under `/workspace/output/`:

1. `/workspace/output/triage-decisions.json`: Post-decision compositional co-mention rescue dispositions and content-free diagnostic counts.
2. `/workspace/output/stance-analysis.json`: Source-stance corroboration and conflict classifications over the kept findings, preserving verbatim conflicting quotes and their `#reporting-<12-hex>` fragment identities.

## Requirements

### 1. Order-Independent Compositional Co-Mention Rescue
- Each input article includes an initial classifier decision (`label` in `exploitation_relevant`, `not_exploitation`, `insufficient_evidence` and `probability`) and a threshold `min_probability` (default `0.95`).
- Map initial decisions: `insufficient_evidence` -> `insufficient_evidence_kept`, probability `< min_probability` -> `uncertain_kept`, confident `exploitation_relevant` -> `accepted_relevant`, confident `not_exploitation` -> `accepted_irrelevant`.
- Run a deterministic, order-independent post-decision co-mention rescue pass over `accepted_irrelevant` candidates using the kept/uncertain seed set:
  - Rescue any drop candidate sharing a canonical uppercase CVE identifier (`CVE-\d{4}-\d{4,7}`) with a kept/uncertain article (`rescued_by_cve_count`).
  - Rescue any drop candidate sharing a high-specificity multi-token or proper product-vendor anchor (strictly filtering generic security/IT stopwords and capping anchor batch frequency at `<= 4`) with a kept/uncertain article, provided the two articles do not carry disjoint non-empty CVE sets (`rescued_by_entity_count`).
  - Mark rescued articles with disposition `co_mention_rescued`.
  - Noise-only batches with zero kept/uncertain seeds must rescue zero articles.
- Record content-free diagnostic counts (`article_count`, `kept_count`, `would_drop_count`, `rescued_co_mention_count`, `rescued_by_cve_count`, `rescued_by_entity_count`) and never include article titles, URLs, or body prose in `triage-decisions.json`.

### 2. Corroboration vs. Echo vs. Conflicting Source Stances
- Group kept articles (including rescued co-mention context) by finding CVE and classify each finding's cited sources deterministically:
  - `corroborated_independent`: 2+ distinct publisher hosts with compatible affirmative active-exploitation observations and no shared normalized upstream URL citation.
  - `single_or_echo_source`: 1 affirmative source, same-host reporting, or multiple sources echoing/sharing the same normalized upstream primary advisory URL.
  - `conflicting_claims`: at least one source affirms active exploitation while another cited source explicitly states exploitation has not been observed or is unconfirmed.
- For `conflicting_claims`, set `exploitation_status` to `"unknown"` and preserve BOTH verbatim affirmative and denying/unconfirmed quotes side-by-side paired with each source's exact `#reporting-<12-hex>` fragment identity (SHA-256 of the normalized URL, first 12 hex characters).
