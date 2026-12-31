import { Effect, Predicate, Schema } from "effect";

import { Sha1HexSchema, Sha256HexSchema, sha256 } from "./canonical";
import type { SiteConfig } from "./config";
import { AdmissionError, errorMessage } from "./errors";
import { GitClient, createGit } from "./git";
import type { FetchUrlFn } from "./proof";
import { LAYOUT, SHA1, SHA256, releaseKeyOf } from "./release";
import { createRepairBudget } from "./repair-budget";
import { createRequestBudget } from "./request-budget";
import {
  requestTimeoutMs,
  requestedWaitMs,
  retryWithin,
  startTimeLimit,
} from "./retry";
import {
  MonotonicNowFn,
  NowFn,
  SleepFn,
  defaultNow,
  defaultSleep,
  runEffectPromise,
  withClock,
} from "./runtime";
import { StateRecord, createStore } from "./store";
import { createVerificationBudget } from "./verification-budget";

export const DIGEST_REPOSITORY = "ricomanifesto/SentryDigest";
// Five 30-second downloads and 50 seconds of waits fit, so only a longer wait
// that the server asks for can reach this limit.
export const SNAPSHOT_TIME_LIMIT_MS = 240_000;
export const SNAPSHOT_FEED_PATH = `${LAYOUT.payloadPrefix}feed.xml`;

const NEW_SHAPE_FIELDS = [
  "digest_content_digest",
  "feed_sha256",
  "news_data_sha256",
  "payload_digest",
  "release_key",
  "release_ref",
  "schema",
  "site",
  "source_revision",
] as const;

export const KeyStageSchema = Schema.Literals([
  "admitted",
  "invoked",
  "completed",
  "unresolved",
  "readmitted",
  "abandoned",
]);
export type KeyStage = typeof KeyStageSchema["Type"];

export const AdmittedKeyRecordSchema = Schema.Struct({
  stage: Schema.Literal("admitted"),
  admission_key: Schema.String,
  run_id: Schema.optional(Schema.String),
});

export const InvokedKeyRecordSchema = Schema.Struct({
  stage: Schema.Literal("invoked"),
  admission_key: Schema.String,
  run_id: Schema.optional(Schema.String),
  handle: Schema.optional(Schema.String),
});

export const CompletedKeyRecordSchema = Schema.Struct({
  stage: Schema.Literal("completed"),
  admission_key: Schema.String,
  run_id: Schema.optional(Schema.String),
  outcome: Schema.optional(Schema.String),
});

export const UnresolvedKeyRecordSchema = Schema.Struct({
  stage: Schema.Literal("unresolved"),
  admission_key: Schema.String,
  run_id: Schema.optional(Schema.String),
  outcome: Schema.optional(Schema.String),
});

export const ReadmittedKeyRecordSchema = Schema.Struct({
  stage: Schema.Literal("readmitted"),
  admission_key: Schema.String,
  run_id: Schema.optional(Schema.String),
});

export const AbandonedKeyRecordSchema = Schema.Struct({
  stage: Schema.Literal("abandoned"),
  admission_key: Schema.String,
  run_id: Schema.optional(Schema.String),
  outcome: Schema.optional(Schema.String),
});

export const KeyLifecycleRecordSchema = Schema.Union([
  AdmittedKeyRecordSchema,
  InvokedKeyRecordSchema,
  CompletedKeyRecordSchema,
  UnresolvedKeyRecordSchema,
  ReadmittedKeyRecordSchema,
  AbandonedKeyRecordSchema,
]);
export type KeyLifecycleRecord = typeof KeyLifecycleRecordSchema["Type"];

const isKeyLifecycleRecord = Schema.is(KeyLifecycleRecordSchema);

const KEY_STAGES: ReadonlySet<KeyStage> = new Set([
  "admitted",
  "invoked",
  "completed",
  "unresolved",
  "readmitted",
  "abandoned",
]);
const ACTIVE_STAGES: ReadonlySet<KeyStage> = new Set([
  "admitted",
  "invoked",
  "completed",
  "unresolved",
]);
const IN_FLIGHT_STAGES: ReadonlySet<KeyStage> = new Set([
  "admitted",
  "invoked",
]);
const UNRESOLVED_STAGES: ReadonlySet<KeyStage> = new Set([
  "invoked",
  "unresolved",
]);
const IN_FLIGHT_OR_UNRESOLVED: ReadonlySet<KeyStage> = new Set([
  "admitted",
  "invoked",
  "unresolved",
]);

// Outcomes that settle an invoked generation: the generator finished, so a
// report was published, retained, found unchanged or refused by validation.
export const CONCLUSIVE_OUTCOMES = new Set([
  "published",
  "unchanged",
  "not-published",
  "retained",
  "recovered",
]);

export const NewShapeEventSchema = Schema.Struct({
  schema: Schema.Literal("sentrydigest-release/v1"),
  site: Schema.Literal("SentryDigest"),
  release_key: Sha256HexSchema,
  release_ref: Sha1HexSchema,
  source_revision: Sha1HexSchema,
  payload_digest: Sha256HexSchema,
  digest_content_digest: Sha256HexSchema,
  feed_sha256: Sha256HexSchema,
  news_data_sha256: Sha256HexSchema,
});

export const LegacyShapeEventSchema = Schema.Struct({
  ref: Schema.String,
  sha: Sha1HexSchema,
});

export type NewShapeEvent = typeof NewShapeEventSchema["Type"];
export type LegacyShapeEvent = typeof LegacyShapeEventSchema["Type"];

const isNewShapeEvent = Schema.is(NewShapeEventSchema);
const isLegacyShapeEvent = Schema.is(LegacyShapeEventSchema);

export function snapshotFeedUrl(releaseRef: string): string {
  if (!SHA1.test(releaseRef || "")) {
    throw new AdmissionError({
      message: "snapshot requires a full artifact commit id",
    });
  }
  return `https://raw.githubusercontent.com/${DIGEST_REPOSITORY}/${releaseRef}/${SNAPSHOT_FEED_PATH}`;
}

function validateNewShape(payload: Record<string, unknown>): string | null {
  const keys = Object.keys(payload).sort();
  if (keys.join(",") !== NEW_SHAPE_FIELDS.join(",")) {
    return "unexpected or missing fields";
  }
  if (
    payload.schema !== "sentrydigest-release/v1" ||
    payload.site !== "SentryDigest"
  ) {
    return "not a SentryDigest release event";
  }
  for (const field of [
    "release_key",
    "payload_digest",
    "digest_content_digest",
    "feed_sha256",
    "news_data_sha256",
  ] as const) {
    if (typeof payload[field] !== "string" || !SHA256.test(payload[field])) {
      return `${field} is not a SHA-256 digest`;
    }
  }
  for (const field of ["release_ref", "source_revision"] as const) {
    if (typeof payload[field] !== "string" || !SHA1.test(payload[field])) {
      return `${field} is not a full commit id`;
    }
  }
  if (!isNewShapeEvent(payload)) {
    return "unexpected or missing fields";
  }
  return null;
}

type Classification =
  | { readonly ok: false; readonly invalid: string }
  | { readonly ok: true; readonly kind: "intent"; readonly key: string }
  | {
      readonly ok: true;
      readonly kind: "release";
      readonly key: string;
      readonly payload: NewShapeEvent;
    }
  | { readonly ok: true; readonly kind: "legacy"; readonly key: string };

function classify(params: {
  readonly eventName: string;
  readonly payload: unknown;
  readonly runId: string | number;
}): Classification {
  const { eventName, payload, runId } = params;
  if (eventName === "schedule" || eventName === "workflow_dispatch") {
    return { ok: true, kind: "intent", key: `run:${runId}` };
  }
  if (eventName !== "repository_dispatch") {
    return { ok: false, invalid: `event ${eventName} cannot request generation` };
  }
  if (!Predicate.isObject(payload)) {
    return { ok: false, invalid: "missing client payload" };
  }
  const obj = payload as Record<string, unknown>;
  if ("release_key" in obj || "schema" in obj) {
    const problem = validateNewShape(obj);
    if (problem) return { ok: false, invalid: problem };
    return {
      ok: true,
      kind: "release",
      key: `digest:${String(obj.source_revision)}`,
      payload: obj as NewShapeEvent,
    };
  }
  if (
    Object.keys(obj).sort().join(",") === "ref,sha" &&
    obj.ref === "refs/heads/main" && isLegacyShapeEvent(obj)
  ) {
    return { ok: true, kind: "legacy", key: `digest:${obj.sha}` };
  }
  return {
    ok: false,
    invalid: "payload is neither the release shape nor the legacy shape",
  };
}

function identityMismatches(
  payload: NewShapeEvent,
  descriptor: Record<string, unknown>,
  receipt: Record<string, unknown>,
  artifactBranch: string,
): Array<string> {
  const identity = Predicate.isObject(descriptor.content_identity)
    ? (descriptor.content_identity as Record<string, unknown>)
    : {};
  const pairs: Array<[string, unknown, unknown]> = [
    ["descriptor site", descriptor.site, "SentryDigest"],
    ["descriptor kind", descriptor.kind, "release"],
    [
      "descriptor release_key",
      descriptor.release_key,
      releaseKeyOf({
        site: String(descriptor.site ?? ""),
        kind: String(descriptor.kind ?? ""),
        sourceRevision: String(descriptor.source_revision ?? ""),
        payloadDigest: String(descriptor.payload_digest ?? ""),
        rollbackOf:
          typeof descriptor.rollback_of === "string"
            ? descriptor.rollback_of
            : "",
      }),
    ],
    ["source_revision", payload.source_revision, descriptor.source_revision],
    ["payload_digest", payload.payload_digest, descriptor.payload_digest],
    [
      "digest_content_digest",
      payload.digest_content_digest,
      identity.digest_content_digest,
    ],
    ["feed_sha256", payload.feed_sha256, identity.feed_sha256],
    ["news_data_sha256", payload.news_data_sha256, identity.news_data_sha256],
    ["receipt release_key", receipt.release_key, payload.release_key],
    ["receipt git_commit_sha", receipt.git_commit_sha, payload.release_ref],
    ["receipt repository", receipt.repository, DIGEST_REPOSITORY],
    ["receipt git_ref", receipt.git_ref, artifactBranch],
    ["receipt environment", receipt.environment, "production"],
  ];
  return pairs
    .filter(([, actual, expected]) => actual !== expected)
    .map(([name]) => `${name} differs from the serving release`);
}

export function findAdmissionReport(params: {
  readonly git: Pick<GitClient, "run">;
  readonly ref: string;
  readonly key: string;
  readonly feedUrl?: string;
  readonly reportPath: string;
}): string | null {
  const { git, ref, key, feedUrl, reportPath } = params;
  const format =
    "%H%x1f%(trailers:key=Admission-Key,valueonly,separator=%x1d)%x1f%(trailers:key=Admission-Feed,valueonly,separator=%x1d)%x1e";
  const output = git.run(["log", ref, `--format=${format}`, "--", reportPath]);
  for (const chunk of output.split("\x1e")) {
    const [commit, keys, feeds] = chunk.trim().split("\x1f");
    if (commit && keys === key && feeds === (feedUrl || "none")) return commit;
  }
  return null;
}

type KeyedStateRecord = StateRecord & KeyLifecycleRecord;

function latestByKey(
  records: ReadonlyArray<StateRecord>,
): Map<string, KeyedStateRecord> {
  const latest = new Map<string, KeyedStateRecord>();
  for (const r of records) {
    if (isKeyLifecycleRecord(r) && KEY_STAGES.has(r.stage)) {
      latest.set(r.admission_key, r as KeyedStateRecord);
    }
  }
  return latest;
}

const lastOf = (
  records: ReadonlyArray<StateRecord>,
  key: string,
  stage: string,
): StateRecord | undefined =>
  records.findLast((r) => r.admission_key === key && r.stage === stage);

function completedRecord(
  admitted: StateRecord,
  params: {
    readonly key: string;
    readonly run: string;
    readonly outcome: string;
    readonly binding?: string;
  },
): StateRecord {
  return {
    stage: "completed",
    admission_key: params.key,
    run_id: params.run,
    outcome: params.outcome,
    binding: params.binding || admitted.binding,
    release_key: admitted.release_key,
    digest_content_digest: admitted.digest_content_digest,
  };
}

class RefusedRequest extends Error {
  constructor(
    message: string,
    readonly retryAfterMs: number,
  ) {
    super(message);
  }
}

class SnapshotFetchUnsatisfied {
  readonly _tag = "SnapshotFetchUnsatisfied" as const;
  constructor(
    readonly reason: string,
    readonly retryAfterMs: number,
  ) {}
}

export interface CreateAdmissionOptions {
  readonly repoRoot: string;
  readonly remote: string;
  readonly config: Readonly<SiteConfig>;
  readonly consumer: string;
  readonly fetchUrl: FetchUrlFn;
  readonly findRecoveredReport?: (
    key: string,
    admitted: StateRecord,
  ) => Promise<boolean> | boolean;
  readonly stateBranch?: string;
  readonly bindingAttempts?: number;
  readonly bindingBaseDelayMs?: number;
  readonly sleep?: SleepFn;
  readonly now?: NowFn;
  readonly monotonic?: MonotonicNowFn;
  readonly git?: GitClient;
  readonly gitEnv?: NodeJS.ProcessEnv;
  readonly hooks?: {
    beforeClaim?: () => Promise<void> | void;
  };
}

export function createAdmission(options: CreateAdmissionOptions) {
  const {
    repoRoot,
    remote,
    config,
    consumer,
    fetchUrl,
    findRecoveredReport = async () => false,
    stateBranch = "publication-admission",
    bindingAttempts = 5,
    bindingBaseDelayMs = 5000,
    sleep = defaultSleep,
    now = defaultNow,
    monotonic,
    gitEnv = process.env,
    hooks = {},
  } = options;

  if (consumer !== config.site || consumer === "SentryDigest") {
    throw new AdmissionError({
      message: `${consumer} is not this consumer site`,
    });
  }

  const git = options.git ?? createGit(repoRoot, { env: gitEnv });
  const store = createStore({
    git,
    remote,
    branch: stateBranch,
    site: consumer,
    now,
    message: "Record generation admission",
  });
  const digestOrigin = config.origins.SentryDigest.production;

  async function skip(
    base: Record<string, unknown>,
    decision: string,
    extra: Record<string, unknown> = {},
  ) {
    await store.append(() => [{ stage: "skipped", decision, ...base, ...extra }]);
    return {
      decision,
      admission_key: base.admission_key as string,
      exit_code: 0,
      ...extra,
    };
  }

  async function reject(
    base: Record<string, unknown>,
    decision: string,
    reason: string,
  ) {
    await store.append(() => [
      { stage: "rejected", decision, reason, ...base },
    ]);
    return { decision, reason, exit_code: 1 };
  }

  async function guardUncertain(
    records: ReadonlyArray<StateRecord>,
    params: { readonly runId: string; readonly readmit: boolean },
  ): Promise<Record<string, unknown> | null> {
    const { runId, readmit } = params;
    for (const [key, latest] of latestByKey(records)) {
      if (!UNRESOLVED_STAGES.has(latest.stage)) continue;
      const admitted = lastOf(records, key, "admitted") || {};
      // Bind recovery and readmission to the episode we actually inspected.
      // An admission key can recur, even with the same run and handle.
      const index = records.lastIndexOf(latest);
      const unchanged = (current: ReadonlyArray<StateRecord>) =>
        latestByKey(current).get(key) === current[index] &&
        current[index] !== undefined &&
        JSON.stringify(current[index]) === JSON.stringify(latest);
      if (latest.stage === "invoked" && latest.handle && !readmit) {
        const { appended } = await store.append((current) => unchanged(current)
          ? [{ stage: "invoked", admission_key: key, run_id: runId,
               handle: latest.handle, reattached_from: latest.run_id }]
          : []);
        if (!appended.length) return { decision: "uncertain", uncertain_key: key, exit_code: 0 };
        return {
          decision: "reattach",
          admission_key: key,
          reattach_handle: latest.handle,
          feed_url: admitted.feed_url,
          binding: admitted.binding,
          exit_code: 0,
        };
      }
      if (await findRecoveredReport(key, admitted)) {
        await store.append((current) =>
          unchanged(current)
            ? [
                completedRecord(admitted, {
                  key,
                  run: runId,
                  outcome: "recovered",
                }),
              ]
            : [],
        );
        continue;
      }
      if (readmit) {
        const lastInvoked = lastOf(records, key, "invoked");
        const abandonedHandle =
          latest.stage === "invoked" && latest.handle
            ? latest.handle
            : lastInvoked?.handle;
        await store.append((current) =>
          unchanged(current)
            ? [
                {
                  stage: "readmitted",
                  admission_key: key,
                  run_id: runId,
                  ...(abandonedHandle !== undefined
                    ? { abandoned_handle: abandonedHandle }
                    : {}),
                },
              ]
            : [],
        );
        continue;
      }
      return { decision: "uncertain", uncertain_key: key, exit_code: 0 };
    }
    return null;
  }

  async function fetchBytes(url: string, timeoutMs?: number): Promise<Buffer> {
    const response = await fetchUrl(url, { timeoutMs });
    if (response.status !== 200) {
      throw new RefusedRequest(
        `${url} returned ${response.status}`,
        requestedWaitMs(response, now().getTime()),
      );
    }
    return Buffer.isBuffer(response.body)
      ? response.body
      : Buffer.from(response.body ?? "");
  }

  async function fetchJson(url: string): Promise<Record<string, unknown>> {
    const parsed = JSON.parse((await fetchBytes(url)).toString("utf8")) as unknown;
    if (!Predicate.isObject(parsed)) {
      throw new AdmissionError({ message: `${url} did not return a JSON object` });
    }
    return parsed as Record<string, unknown>;
  }

  async function bindRelease(
    payload: NewShapeEvent,
  ): Promise<
    | { readonly decision: "bound"; readonly feed_url: string }
    | { readonly decision: "superseded-by-origin"; readonly served_release_key: unknown }
    | { readonly decision: "binding-unavailable"; readonly reason: string }
    | { readonly decision: "rejected-inconsistent"; readonly reason: string }
    | { readonly decision: "binding-failed"; readonly reason: string }
  > {
    let descriptor: Record<string, unknown>;
    let receipt: Record<string, unknown>;
    try {
      descriptor = await fetchJson(`${digestOrigin}${LAYOUT.descriptor}`);
    } catch (error) {
      return { decision: "binding-unavailable", reason: errorMessage(error) };
    }
    if (descriptor.release_key !== payload.release_key) {
      return {
        decision: "superseded-by-origin",
        served_release_key: descriptor.release_key,
      };
    }
    try {
      receipt = await fetchJson(`${digestOrigin}${LAYOUT.receipt}`);
    } catch (error) {
      return { decision: "binding-unavailable", reason: errorMessage(error) };
    }
    const mismatches = identityMismatches(
      payload,
      descriptor,
      receipt,
      config.artifact_branch,
    );
    if (mismatches.length > 0) {
      return { decision: "rejected-inconsistent", reason: mismatches.join("; ") };
    }
    const url = snapshotFeedUrl(payload.release_ref);
    if (bindingAttempts <= 0) {
      return { decision: "binding-failed", reason: "not fetched" };
    }

    const fetchSnapshot = Effect.flatMap(startTimeLimit(SNAPSHOT_TIME_LIMIT_MS), (limit) =>
      Effect.tryPromise({
        try: async () => fetchBytes(url, requestTimeoutMs(limit)),
        catch: (error) =>
          new SnapshotFetchUnsatisfied(
            errorMessage(error),
            error instanceof RefusedRequest ? error.retryAfterMs : 0,
          ),
      }).pipe(
        Effect.flatMap((bytes) =>
          sha256(bytes) === payload.feed_sha256
            ? Effect.succeed({
                decision: "bound" as const,
                feed_url: url,
              })
            : Effect.fail(
                new SnapshotFetchUnsatisfied(
                  "snapshot bytes differ from feed_sha256",
                  0,
                ),
              ),
        ),
        Effect.retry(
          retryWithin(limit, {
            retries: bindingAttempts - 1,
            backoffMs: (attempt) => bindingBaseDelayMs * attempt,
          }),
        ),
      ),
    ).pipe(
      Effect.catchTag("SnapshotFetchUnsatisfied", (failed) =>
        Effect.succeed({
          decision: "binding-failed" as const,
          reason: failed.reason,
        }),
      ),
    );

    return runEffectPromise(withClock(fetchSnapshot, { now, sleep, monotonic }));
  }

  async function admit(params: {
    readonly eventName: string;
    readonly payload: unknown;
    readonly runId: string | number;
    readonly runAttempt: string | number;
    readonly readmit?: boolean;
  }): Promise<Record<string, unknown>> {
    const { eventName, payload, runId, runAttempt, readmit = false } = params;
    const event = classify({ eventName, payload, runId });
    const run = String(runId);
    const base = {
      run_id: run,
      run_attempt: String(runAttempt),
      event: eventName,
    };
    if (!event.ok || !run.trim()) {
      return reject(base, "rejected-invalid", event.ok ? "missing run id" : event.invalid);
    }
    // An old sender supplies a source id only. Resolve it against production,
    // then pass through the exact same receipt, deduplication and byte checks.
    let classified: Exclude<Classification, { ok: false } | { kind: "legacy" }>;
    if (event.kind === "legacy") {
      let descriptor, receipt;
      try {
        descriptor = await fetchJson(`${digestOrigin}${LAYOUT.descriptor}`);
        receipt = await fetchJson(`${digestOrigin}${LAYOUT.receipt}`);
      } catch (error) {
        return skip({ ...base, admission_key: event.key }, "binding-unavailable", { reason: errorMessage(error) });
      }
      const identity = descriptor.content_identity as Record<string, unknown> | undefined;
      const release = classify({ eventName, runId, payload: {
        schema: "sentrydigest-release/v1", site: "SentryDigest",
        source_revision: descriptor.source_revision, release_key: descriptor.release_key,
        release_ref: receipt.git_commit_sha, payload_digest: descriptor.payload_digest,
        digest_content_digest: identity?.digest_content_digest, feed_sha256: identity?.feed_sha256,
        news_data_sha256: identity?.news_data_sha256,
      } });
      if (!release.ok || release.kind !== "release" || release.key !== event.key) {
        return reject(base, "rejected-inconsistent", "legacy event does not name the serving release");
      }
      classified = release;
    } else {
      classified = event;
    }
    const key = classified.key;
    const keyed = { ...base, admission_key: key };

    let { records } = await store.read();
    const guarded = await guardUncertain(records, { runId: run, readmit });
    if (guarded) {
      if (guarded.decision === "uncertain") {
        await skip(keyed, "uncertain", {
          uncertain_key: guarded.uncertain_key,
        });
      }
      return guarded;
    }
    ({ records } = await store.read());

    const own = latestByKey(records).get(key);
    if (own && own.stage === "admitted" && own.run_id === run) {
      return {
        decision: "admitted",
        admission_key: key,
        resumed: true,
        feed_url: own.feed_url,
        binding: own.binding,
        exit_code: 0,
      };
    }

    const conflict = (current: ReadonlyArray<StateRecord>): string | null => {
      const latest = latestByKey(current);
      const currentStage = latest.get(key)?.stage;
      if (currentStage !== undefined && ACTIVE_STAGES.has(currentStage)) {
        return "skipped-duplicate";
      }
      if (classified.kind !== "release") return null;
      const content = classified.payload.digest_content_digest;
      for (const [other, record] of latest) {
        if (
          other !== key &&
          IN_FLIGHT_OR_UNRESOLVED.has(record.stage) &&
          lastOf(current, other, "admitted")?.digest_content_digest === content
        ) {
          return "skipped-duplicate-content";
        }
      }
      const lastEvent = current.findLast(
        (r) => r.stage === "completed" && Boolean(r.digest_content_digest),
      );
      return lastEvent?.digest_content_digest === content
        ? "skipped-duplicate-content"
        : null;
    };

    const early = conflict(records);
    if (early) {
      return skip(
        keyed,
        early,
        classified.kind === "release"
          ? { release_key: classified.payload.release_key }
          : {},
      );
    }

    let claim: StateRecord = { ...keyed, stage: "admitted", binding: "none" };
    if (classified.kind === "release") {
      const bound = await bindRelease(classified.payload);
      if (bound.decision === "rejected-inconsistent") {
        return reject(
          { ...keyed, release_key: classified.payload.release_key },
          bound.decision,
          bound.reason,
        );
      }
      if (bound.decision !== "bound") {
        const { decision, ...detail } = bound;
        return skip(keyed, decision, {
          release_key: classified.payload.release_key,
          ...detail,
        });
      }
      claim = {
        ...claim,
        binding: "feed-bytes",
        feed_url: bound.feed_url,
        release_key: classified.payload.release_key,
        release_ref: classified.payload.release_ref,
        source_revision: classified.payload.source_revision,
        digest_content_digest: classified.payload.digest_content_digest,
        feed_sha256: classified.payload.feed_sha256,
      };
    }

    type ClaimDecision =
      | { readonly decision: "admitted" }
      | { readonly decision: "uncertain"; readonly uncertainKey: string }
      | { readonly decision: string };

    const { value } = await store.append<ClaimDecision>(async (current) => {
      if (hooks.beforeClaim) await hooks.beforeClaim();
      if (!readmit) {
        for (const [otherKey, record] of latestByKey(current)) {
          if (otherKey !== key && UNRESOLVED_STAGES.has(record.stage)) {
            return {
              append: [
                {
                  stage: "skipped",
                  decision: "uncertain",
                  uncertain_key: otherKey,
                  ...keyed,
                },
              ],
              value: { decision: "uncertain", uncertainKey: otherKey },
            };
          }
        }
      }
      const decided = conflict(current);
      return decided
        ? {
            append: [{ stage: "skipped", decision: decided, ...keyed }],
            value: { decision: decided },
          }
        : { append: [claim], value: { decision: "admitted" } };
    });
    if (!value || value.decision !== "admitted") {
      if (value?.decision === "uncertain" && "uncertainKey" in value) {
        return {
          decision: "uncertain",
          uncertain_key: value.uncertainKey,
          exit_code: 0,
        };
      }
      return {
        decision: value?.decision ?? "skipped-duplicate",
        admission_key: key,
        exit_code: 0,
      };
    }
    return {
      decision: "admitted",
      admission_key: key,
      feed_url: claim.feed_url,
      binding: claim.binding,
      exit_code: 0,
    };
  }

  async function invoked(params: {
    readonly admissionKey: string;
    readonly runId: string | number;
    readonly handle?: string;
  }): Promise<void> {
    const { admissionKey, runId, handle } = params;
    const run = String(runId);
    const { value } = await store.append<string | undefined>((current) => {
      const latest = latestByKey(current).get(admissionKey);
      if (
        !latest ||
        !IN_FLIGHT_STAGES.has(latest.stage) ||
        latest.run_id !== run
      ) {
        throw new AdmissionError({
          message: `${admissionKey} is not claimed by run ${run}; generation must not start`,
        });
      }
      if (latest.stage === "admitted") {
        for (const [other, record] of latestByKey(current)) {
          if (other !== admissionKey && UNRESOLVED_STAGES.has(record.stage)) {
            return {
              append: [
                {
                  stage: "abandoned",
                  admission_key: admissionKey,
                  run_id: run,
                  outcome: "blocked-by-unresolved",
                  blocked_by: other,
                },
              ],
              value: other,
            };
          }
        }
      }
      return [
        {
          stage: "invoked",
          admission_key: admissionKey,
          run_id: run,
          ...(handle ? { handle } : {}),
        },
      ];
    });
    if (value) {
      throw new AdmissionError({
        message: `${value} has an unresolved invocation; generation must not start`,
      });
    }
  }

  async function complete(params: {
    readonly admissionKey: string;
    readonly runId: string | number;
    readonly outcome: string;
    readonly binding?: string;
  }): Promise<string> {
    const { admissionKey, runId, outcome, binding } = params;
    const run = String(runId);
    const { appended } = await store.append((current) => {
      const latest = latestByKey(current).get(admissionKey);
      const admitted = lastOf(current, admissionKey, "admitted");
      if (
        !admitted ||
        !latest ||
        !IN_FLIGHT_STAGES.has(latest.stage) ||
        !run.trim() || latest.run_id !== run
      ) {
        throw new AdmissionError({
          message: `${admissionKey} is not in flight`,
        });
      }
      const ended = { admission_key: admissionKey, run_id: run, outcome };
      if (latest.stage === "admitted") return [{ stage: "abandoned", ...ended }];
      if (!CONCLUSIVE_OUTCOMES.has(outcome)) {
        return [{ stage: "unresolved", ...ended }];
      }
      return [completedRecord(admitted, { key: admissionKey, run, outcome, binding })];
    });
    return String(appended[0].stage);
  }

  function requireOwner(
    records: ReadonlyArray<StateRecord>,
    key: string,
    run: string,
  ): number {
    const latest = latestByKey(records).get(key);
    if (!latest || latest.stage !== "invoked" || latest.run_id !== run) {
      throw new AdmissionError({ message: "request admission not owned" });
    }
    const admittedIndex = records.findLastIndex(
      (r) => r.admission_key === key && r.stage === "admitted",
    );
    if (admittedIndex < 0 || records[admittedIndex].run_id !== run) {
      throw new AdmissionError({ message: "request episode not owned" });
    }
    return admittedIndex;
  }

  const requests = createRequestBudget({ store, now, requireOwner });
  const repairs = createRepairBudget({ store, requireOwner });
  const verification = createVerificationBudget({
    store,
    now,
    requireOwner(records, key, run) {
      const index = requireOwner(records, key, run);
      if (
        consumer !== "SentryInsight" ||
        records[index].event !== "workflow_dispatch" ||
        records[index].run_attempt !== "1" ||
        key !== `run:${run}`
      ) {
        throw new AdmissionError({
          message: "verification requires an owned first manual attempt",
        });
      }
      return index;
    },
  });

  return {
    admit,
    complete,
    invoked,
    ...requests,
    ...repairs,
    reserveVerification: verification.reserve,
    claimVerificationTriage: verification.claimTriage,
    assertVerificationReport: verification.assertReport,
    readState: () => store.read(),
  };
}
