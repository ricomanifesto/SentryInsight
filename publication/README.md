# Production publication

This directory holds the publisher that moves accepted static content to the
production artifact branch, the hosting adapter that branch carries, and the
admission checks the report generators use for SentryDigest release events.
The library, adapter and tests are identical in SentryDigest, SentryInsight
and GRCInsight; only `site.json` differs.

## Configuration: `site.json`

- `origins`: each site's legacy Pages root, its production origin, and which
  of the two its pages currently emit. Validators accept either configured
  origin; emitted URLs change only when `emitted` is switched.
- `publication`: `mode` and `proof`, read at each source revision. The legal
  states, in order, are `disabled/off`, `prepare/off`, `prepare/on` and
  `active/on`. In `disabled` the publisher builds and validates without
  writing any branch.
- `payload_builder`: the repository's static builder, which produces the
  accepted public payload from a pinned commit.

## Release flow

1. Before build and again before pushing a release, the publisher verifies
   the source belongs to remote main and its publication policy still matches
   current main. Disabled sources can only validate. The publisher builds the
   payload for that exact source commit and writes a
   release descriptor (`_release/descriptor.json`) with the payload digest,
   source revision, content identity and expected origin and repository.
2. It commits the payload under `site/`, the descriptor, the adapter and
   `vercel.json` to the `vercel-production` branch with compare-and-set, only
   past a terminal tip: none, pre-boundary, proved serving, or a provider
   failure attested by an operator. Otherwise the new source is held. Status
   belongs to the exact artifact commit, so a later commit that repeats a
   release key (a second rollback to the same target) is proved on its own.
3. The provider builds that branch with `node _publication/build.js`. The
   adapter refuses a release with proof off, a payload that differs from its
   descriptor, or a build that is not the production build of
   `vercel-production` for the expected repository and host. It then serves
   the payload, the descriptor, a build receipt and
   `_release/served-inventory.txt`.
4. With proof on, the publisher proves the production origin serves exactly
   that release: listing, descriptor, receipt fields, every payload file in batches of six, and a 404
   for the adapter and `vercel.json`. It makes up to six attempts within ten
   minutes, waits included. It waits longer between attempts when the origin
   sends `Retry-After`, and stops when that wait does not fit. A check that
   runs out of time is recorded as `verification-failed`.
5. SentryDigest then notifies each downstream site whose last delivered
   content differs, only when publication is `active` both in the release
   and at the current `main` head. Before every send it checks again that
   the release is still the artifact tip, still proved at the production
   origin in one attempt of at most two minutes, and that `main` is still
   `active`; otherwise delivery is held and
   the next run sends only the consumers still missing.

Restrict writes to the production artifact, state and admission branches to
the authorized publisher and generator identities. The Git comparisons and
segment hashes detect drift and competing writes. They do not authenticate a
writer permitted to replace both a record and its hash.

State records live on the `publication-state` branch; nothing operational
is served. An enabled publish first resumes any unfinished release work.
A disabled publish skips that step, even after a failed verification or a
regressed alias. Explicit recovery commands remain available.
Both `publication-state` and `publication-admission` automatically seal
historical records into content-verified `segments/*.json` chunks
(`schema_version: 2`) once the active `state.json` tail exceeds 200 records.

Each Git command may take 45 seconds and all Git commands of one run 150; a
payload build may take two minutes. The publisher ends a command that reaches
its limit together with the helpers it started. It never reads such a command
as an absent file, a negative answer or a rejected source. When a push is cut
off or fails, the publisher asks the remote: a commit that landed counts as
pushed, even if another writer already built on it. If the remote does not
answer, the run reports the outcome as unknown and the next run reads what is
there. The publisher sends a release only while a minute of Git time is left to
record it; otherwise the next run sends it.

These limits need a running publisher. If something else ends the publisher, a
Git command it started can go on. A caller that limits an admission command has
to allow it more than 150 seconds.

A rollback targets a release commit that was proved serving and never
attested as a provider failure. Repeating a rollback that is already the tip
is a no-op.

## Generation admission

The report generators record admission on the `publication-admission`
branch around every generation run, whatever the publisher mode, so that
branch is written from the first generation run after these workflows land.
A run is admitted once per Digest commit (`digest:<sha>`) or per scheduled or
manual run (`run:<id>`). A release event must match the descriptor and build
receipt the SentryDigest origin serves, and its generator reads the
commit-addressed feed snapshot. A legacy main-branch event must refer to the
currently served source and passes the same receipt and byte checks. Only the
invoking run can complete its claim. A saved report handle transfers that
right to the reattaching run through a conditional state update. Identical content already in flight or last
analyzed is skipped, including content of a recovered report. Only the run
holding a claim may start the generator, and not while another generation's
outcome is unresolved; a refused claim is released. A run that stops before
invoking releases its claim. A generation that was
cancelled or failed after invoking stays uncertain, and blocks new runs until
its report is recovered (a report commit with the exact `Admission-Key` and
`Admission-Feed` trailers), its saved report handle is re-attached, or an
operator re-admits it with the `readmit` input.

## Commands

```bash
node publication/cli.js publish --source <commit>
node publication/cli.js resume
node publication/cli.js rollback --target <release_key> --reason <text>
node publication/cli.js resolve --release <release_key> --attestation <text>
```

SentryDigest also has `seed` for the activation seed. The report generators
use `admit`, `invoked` and `complete` around each generation.

## Source & Build

The canonical implementation lives in `publication/src/*.ts` (TypeScript +
Effect) and is compiled with `esbuild` into committed zero-dependency CommonJS
runtime artifacts targeting Node 24:

- `publication/kit/_runtime.js` — shared runtime bundle for `publication/cli.js`
  and the CommonJS entry shims under `publication/kit/*.js`.
- `publication/adapter/build.js` — standalone single-file hosting adapter copied
  verbatim onto the `vercel-production` artifact branch as
  `_publication/build.js`.

Rebuild or verify that committed bundles match `publication/src/*.ts`
byte-for-byte (with `effect`, `esbuild`, `typescript`, and `@types/node`
available on `NODE_PATH` or in `node_modules`):

```bash
node publication/build.mjs
node publication/build.mjs --check
node publication/build.mjs --typecheck
```

## Tests

```bash
node --test --test-concurrency=1 publication/test/*.test.js
```

The tests use temporary local repositories, a file-transport remote and a local
server that never answers. They make no outside network calls and require no
runtime `node_modules`.
