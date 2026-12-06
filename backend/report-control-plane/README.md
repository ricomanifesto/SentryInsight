# Report control plane (local, D1-first)

> **SentryInsight production authority boundary:** Production SentryInsight
> generation admission, durable request/repair budgets, and static release proof
> are owned by `publication/` (`.github/workflows/generate-report.yml` and
> `.github/workflows/publish-production.yml`), not by Worker queue execution.
> SentryInsight integrates with this Worker exclusively in **Projection + Research
> Export** mode (`src/control_plane/projection.py`, `contracts/projection.md`,
> `contracts/export.md`), leaving `EXECUTION_URL`/`EXECUTION_TOKEN` and
> `PUBLISHER_URL`/`PUBLISHER_TOKEN` unset so execute and publish routes fail
> closed (`503 execution_unconfigured` / `503 publisher_unconfigured`).

A Cloudflare Worker that keeps SentryInsight's report history in D1 and R2. It supports two modes:

- **Projection (used by SentryInsight):** it records runs that the report workflow already completed, together with their observed deployments, as an immutable history (`contracts/projection.md`). The workflow and `publication/` stay the sole authority for generation and publication.
- **Execution (unused in SentryInsight production):** it admits report requests, hands them to a generic execution service through a Queue, verifies and stores accepted report artifacts in R2, and publishes them through a fenced publisher while keeping the last-good revision.

Either way, a read-only research export serves the history (`contracts/export.md`). The execution service and the publisher are optional. Without them, execution and publication refuse before operation intent or external delivery (`503 execution_unconfigured` / `503 publisher_unconfigured`), and projection and the export still serve. Execution refusals may update bounded authenticated diagnostics.

Tests and the local stack use no account, route, remote binding or credential. `wrangler.staging.toml` declares the staging deployment.

## Authorities

| Store | Owns |
|---|---|
| D1 | operations, article revisions with their evidence kind, per-run article outcomes, artifacts, publications, targets, schedules, refused identity conflicts and the audit of events |
| R2 | immutable bytes: admitted snapshots at `snapshots/<sha256>`, and verified artifacts with their manifests at `artifacts/<sha256>/` |
| The execution service | runs, attempts, leases and execution retries; its contract is `contracts/execution-service.md` |
| The publisher | the published revision and its receipts; its contract is `contracts/publisher.md` |

The Worker is the only writer of D1 and R2, and completion is pulled from the execution service. No transaction spans two stores, so every handoff records durable intent first and is repaired by a single retry owner:

| What needs repair | Owner |
|---|---|
| Unconfirmed sends | the sweeper |
| Enqueued deliveries | the Queue |
| Execution | the execution service |
| Completion of submitted work | the sweeper's status pull |
| Publications | the target claim and the publisher's fence |

Execute admission and staged sources reserve aggregate retained capacity in D1
before snapshot storage. The [admission capacity contract](contracts/admission-capacity.md)
defines exact limits, authenticated diagnostics, migration accounting and the
separate operator procedure needed at capacity.
Follow its quiesced upgrade sequence: old admission/staging writers must be
drained or fenced before inventory and backfill, and producers resume only
after both migrations and the updated Worker have been verified.

## Layout

| Path | Contents |
|---|---|
| `src/` | Worker modules: routes, authentication, identities, strict JSON, admission, delivery, completion, publication and the sweeper |
| `migrations/` | the D1 schema: `0001_init.sql`, `0002_transition_nonce.sql`, `0003_export.sql` for the facts the research export needs, `0004_projection.sql` for the trigger-written change log, projection pipelines and publication observations, `0005_admission_capacity.sql` for capacity and bounded audit storage, and `0006_delivery_revision_bounds.sql` for delivery attempts and stored revision order |
| `contracts/` | product API, execution service, publisher, projection (`projection.md`) and the research export (`export.md`) |
| `cli/report-control.mjs` | a command-line client; `artifact` downloads and verifies an accepted artifact |
| `local/stack.mjs`, `local/serve.mjs` | the local stack on the installed Miniflare/workerd API, plus a runner with a read-only inspection endpoint |
| `tests/` | `node:test` suites against the real local D1, R2 and Queue bindings, a fake execution service and a durable fake publisher (`tests/support/`) |
| `wrangler.toml` | the deployment-shaped declaration of the same bindings; it is not used locally |
| `wrangler.staging.toml` | the same Worker against the provisioned staging D1, R2 and queues; nothing here applies it |
| `local/export-demo.mjs` | a synthetic end-to-end demonstration that writes example export pages to `fixtures/export/` |
| `fixtures/export/` | synthetic export pages, a retained-source response and the demonstration's checks |

## Research export

`GET /v1/export` is a bounded, read-only change feed for downstream consumers such as a newsletter backend; `contracts/export.md` defines its records and consumer rules. To regenerate the synthetic fixtures:

```bash
MINIFLARE_MODULE=/path/to/miniflare/dist/src/index.js node local/export-demo.mjs --out fixtures/export
```

## Running locally

The local stack loads the installed Miniflare module by absolute path. Nothing is downloaded or installed. Miniflare 4 requires Node 22 or newer. `local/serve.mjs` and the complete test suite that includes its inspector require Node 24.10 or newer for native SQLite authorization (verified with Node 24.22 and 25.9); the existing CLI and Worker sources retain their declared runtime range.

```bash
MINIFLARE_MODULE=/path/to/miniflare/dist/src/index.js node --test --test-concurrency=1 'tests/*.test.mjs'
```

`--test-concurrency=1` runs one disposable stack at a time.

For a long-running stack, copy `local/config.example.json` to `local/config.local.json`, fill in absolute paths and synthetic tokens, and run:

```bash
node local/serve.mjs --config local/config.local.json
```

It writes a ready file with the Worker URL and the inspection URL. The authenticated `/sql` inspector opens the configured D1 file through a separate native SQLite connection with `readOnly: true`. A SQLite authorizer permits reads and functions while refusing writes, attachments, connection changes and extension loading. Parameters stay bound; worker writes use their original D1 connection. The adapter derives exactly the configured database filename using Miniflare 4's namespace layout and fails closed if that file or authorizer is unavailable. It does not discover other databases or accept file paths through queries.

Execution and publisher URLs require HTTPS. HTTP is allowed only for numeric loopback (`127.0.0.1` or `[::1]`) test services; URL credentials, fragments and query strings are refused. Authenticated calls use manual redirect handling, and a redirect is an unsuccessful upstream response. No bearer request follows it.

On SIGTERM the engine's own exit hook disposes the workerd runtime and the process exits with status 143 (128 + SIGTERM); that status is the engine's convention, not an application success code, so a caller that owns the process should also confirm that the engine's child processes are gone.

### Queue names

| Variable | Default | Names |
|---|---|---|
| `ADMISSIONS_QUEUE_NAME` | `report-admissions` | the admission queue: the producer behind the `ADMISSIONS` binding and its consumer |
| `DEAD_LETTER_QUEUE_NAME` | `report-admissions-dead` | the admission queue's dead-letter queue and its consumer |

- **One mapping:** `queueNames` in `src/config.js` decides the effective names. The Worker's queue dispatch, the settings every entry point reads, the local stack's producer, consumers and dead-letter link, and the runner's `/queue-dispatch` inspection guard all use it, so they cannot disagree.
- **Grammar:** 1 to 63 lowercase letters, digits and hyphens, starting and ending with a letter or digit. The two names must differ, including when one is set to the other's default. This is a deliberately narrow subset of the platform's naming rule: a padded, upper-case or punctuated name is refused rather than compared.
- **Invalid names fail closed:** every authenticated route answers `503 config_invalid`, the scheduled handler admits nothing, a queue batch is retried without being handled, and the local stack and runner refuse to start. Nothing is written or sent.
- **Unknown queue:** a batch from a queue that is neither effective name is never acknowledged and never handled. A message naming a known operation records one `queue_unknown` event (no queue name, body or other value is stored), and the batch is retried with `QUEUE_RETRY_DELAY_S`, so the Queue's own retry bound still applies. The durable row and the sweeper's bounded re-send recover the operation once the configuration is corrected.
- **Deployment:** `wrangler.toml` declares the default queue topology literally and sets both variables to the defaults. A deployment with other names must change both together; nothing here deploys.

The CLI reads `REPORT_CONTROL_URL` and `REPORT_CONTROL_TOKEN_FILE`:

```bash
node cli/report-control.mjs status <operation_id>
```

## Guarantees that the tests check against stored state

**Admission:**
- Identical requests are one operation, and conflicting reuse of a source revision is refused.
- A failed operation-admission batch rolls back operation and article metadata rows and the sequence number. Its earlier capacity reservation persists, accounting for any retained snapshot and allowing the exact request to retry.
- Aggregate identity and snapshot-byte capacity is reserved atomically before storage. Replays reuse reservations; repeated source staging updates one schedule audit row.

**Delivery:**
- The consumer calls the execution service only after winning a durable claim.
- A late write from an expired claim changes nothing.
- Delayed or dead-lettered messages from an earlier delivery generation are stale.
- A dead-letter notification settles only its current generation with no live claim or terminal decision, corroborated by three durable send attempts or three won main-delivery claims. Platform queue attempts and manual delivery generations are different counters: the declared `max_retries = 2` yields three platform attempts, while a manual retry advances the generation and atomically resets its durable claim counter. The declared queue retry bound and `LIMITS.maxDeliveryAttempts` must stay aligned.
- Incomplete dead-letter evidence stays advisory for the existing bounded sweeper. Old in-flight rows start their new claim counter at zero; reconciliation recovers them through their durable send budget. Unknown operations write no audit event, and advisory diagnostics are bounded to one per durable current generation.
- Unconfirmed sends are bounded, and their exhaustion is recorded.

**Completion:**
- An operation completes only after every artifact part is fetched, length- and hash-checked, stored immutably, and its digest recomputed.
- Wrong, missing, reordered, oversized or stale artifacts are rejected.

**Export:**
- The `export` role reads the export and nothing else, and reading it writes nothing.
- A successful admission replay leaves its operation unchanged, and export reads write nothing. Conflict replays update bounded authenticated refusal summaries. A changed article is a new revision that names its predecessor.
- A refused reuse of a source revision is retained and visible on the existing run, once per distinct refused snapshot.
- Failed, incomplete, excluded and refused outcomes are exported apart from published results.
- Identical text under another URL is a duplicate, not corroboration.
- Retained text is re-verified against its digest before it is returned, and missing or corrupt snapshots are reported, not served.

**Projection:**
- Every uploaded byte is re-verified, and a run with its articles, outcomes and artifact is written in one batch. A repeated projection changes nothing.
- An observed deployment attaches whether it arrives before or after its run.
- The projector role can do nothing else, and a projected run cannot be published through this store.

**Change log:**
- Triggers log every change an exported run reflects, in the same statement as the change. D1 counts trigger-written rows in `meta.changes`, so every guarded write ends in `RETURNING` and is counted by its returned rows (`rowsChanged` in `src/db.js`).

**Publication:**
- One claim wins per target, and a stale candidate is refused.
- An ambiguous effect is settled by observation.
- Settlement is one D1 batch whose target and publication statements are coupled in SQL, so both apply or neither does.

## Limits

- **Inspection runtime:** the native SQLite adapter depends on the documented local Node minimum and the tested Miniflare 4 persistence layout. Its file-backed and live-runner checks cover parameter binding, Unicode, read-only writes and continued worker writes; they do not establish compatibility with another persistence layout.
- **Local emulation only:** local Miniflare/workerd is evidence about the D1, R2 and Queue APIs, not about a production account's consistency, latency or scale.
- **Queue concurrency and persistence:** local Queue consumer concurrency is not emulated; concurrent deliveries are exercised by dispatching to the handler directly. In one local test, a message still pending when the local engine restarted was not observed to be delivered before the sweeper's staleness re-send, and the re-send recovered the operation. That observation is narrower than proof that the message was permanently lost, and it says nothing about the durability of a deployed Queue.
- **Queue names:** the name grammar is checked only against the installed local engine; a deployment's queue declarations are not derived from the variables (see Queue names).
- **Publisher fence:** a real publisher that cannot enforce a candidate sequence keeps only the expected-remote fence.
- **Fakes:** the fake execution service and the durable fake publisher in `tests/support/` are test doubles; no real model or publication is called.
