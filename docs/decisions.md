# Report decisions

## Include the fingerprint in local promotion

A successful analysis can still fail while rendering or copying the site.
Saving its input fingerprint early could cause the next run to skip those
articles while readers still see the old report.

The [workflow](../src/core/workflow.py) stages the report, archive, rendered
files and fingerprint together. The [journal](../src/core/publication_transaction.py)
records prior files and hashes before replacement. A failed copy can roll
back. If a file has changed in the meantime, recovery stops to protect that edit.

This requires temporary storage and can block a later run. Preserve the journal
and follow the [recovery procedure](grounding-and-triage.md#staged-promotion-and-rollback-journal).
When adding a generated file, review the journal's allowed paths and extend
the [copy failure tests](../tests/test_publication_transaction.py).

## Keep source coverage separate from findings

A held source can mention a CVE without supplying enough evidence for a
finding. Counting that mention as a finding would inflate the archive and
give downstream consumers an unsupported claim.

The application writes [coverage metadata](../src/core/source_coverage.py)
into the report. The [findings export](../current-findings.json) lists
findings only. Consumers checking for missing evidence must also read the
report's coverage notice. See the [review tests](../tests/test_reviewed_report.py)
for a held article alongside an independent, publishable finding.
