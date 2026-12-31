import { Effect, Schedule, Schema } from "effect";

import { buildArtifactTree, extractPayload } from "./artifact";
import { inventoryOfDir, sha256 } from "./canonical";
import { CommandStopped } from "./command";
import { PublicationState, SiteConfig, ConsumerConfig, loadSiteConfig } from "./config";
import {
  CompareAndSetLost,
  PublisherError,
  errorMessage,
  isCompareAndSetLost,
} from "./errors";
import { GitClient, createGit } from "./git";
import {
  FetchUrlFn,
  ProofResult,
  SEND_PROOF_TIME_LIMIT_MS,
  proveServing,
} from "./proof";
import {
  BuiltDescriptor,
  LAYOUT,
  ReleaseDescriptor,
  SHA1,
  buildDescriptor,
  parseDescriptor,
} from "./release";
import {
  MonotonicNowFn,
  NowFn,
  SleepFn,
  defaultNow,
  defaultSleep,
  runEffectPromise,
  withTempDir,
} from "./runtime";
import { StateRecord, createStore } from "./store";

export const ReleaseStageSchema = Schema.Literals([
  "released",
  "serving",
  "verification-failed",
  "failed-attested",
  "alias-regressed",
]);
export type ReleaseStage = typeof ReleaseStageSchema["Type"];

export const ReleaseRecordSchema = Schema.Struct({
  stage: ReleaseStageSchema,
  release_ref: Schema.String,
});

const isReleaseRecord = Schema.is(ReleaseRecordSchema);

export type FoldedReleaseStatus =
  | "unrecorded"
  | "released"
  | "serving"
  | "verification-failed"
  | "alias-regressed"
  | "failed-attested";

export type ReleaseStatus = "none" | "pre-boundary" | FoldedReleaseStatus;

export function foldReleaseStatus(
  records: ReadonlyArray<StateRecord>,
  commit: string,
): FoldedReleaseStatus {
  let state: FoldedReleaseStatus = "unrecorded";
  for (const record of records) {
    if (record.release_ref !== commit || !isReleaseRecord(record)) continue;
    switch (record.stage) {
      case "released":
        if (state === "unrecorded") {
          state = "released";
        }
        break;
      case "serving":
        if (
          state === "unrecorded" ||
          state === "released" ||
          state === "verification-failed"
        ) {
          state = "serving";
        }
        break;
      case "verification-failed":
        if (
          state === "unrecorded" ||
          state === "released" ||
          state === "verification-failed" ||
          state === "serving"
        ) {
          state = "verification-failed";
        }
        break;
      case "alias-regressed":
        if (state !== "failed-attested") {
          state = "alias-regressed";
        }
        break;
      case "failed-attested":
        state = "failed-attested";
        break;
    }
  }
  return state;
}

const TERMINAL_DELIVERY = new Set([
  "sent",
  "ineligible",
  "not-applicable",
  "superseded",
]);
const MAX_ADVANCE_ATTEMPTS = 5;
// Git time that has to be left before a send: one command at its limit and the
// rest of the record.
const SEND_RECORD_RESERVE_MS = 60_000;

export interface ArtifactHistoryEntry {
  readonly commit: string;
  readonly releaseKey: string;
  readonly kind?: string;
  readonly sourceRevision?: string;
  readonly payloadDigest?: string;
  readonly proof?: string;
}

export interface PublisherContext {
  readonly tip: string | null;
  readonly entries: Array<ArtifactHistoryEntry>;
  records: Array<StateRecord>;
  readonly boundary: ArtifactHistoryEntry | null;
}

export interface PublisherHooks {
  beforeDelivery?: () => Promise<void> | void;
  afterDispatch?: (consumer: ConsumerConfig) => Promise<void> | void;
  beforeArtifactPush?: () => Promise<void> | void;
  afterArtifactPush?: () => Promise<void> | void;
  beforeResolve?: () => Promise<void> | void;
}

export interface CreatePublisherOptions {
  readonly repoRoot: string;
  readonly remote: string;
  readonly config: Readonly<SiteConfig>;
  readonly buildPayload: (params: {
    readonly sourceRevision: string;
  }) => Promise<{
    readonly payloadDir: string;
    readonly contentIdentity: Record<string, unknown>;
  }>;
  readonly fetchUrl: FetchUrlFn;
  readonly dispatch?: (
    consumer: ConsumerConfig,
    payload: Record<string, unknown>,
  ) => Promise<void> | void;
  readonly readMainHeadPublication?: () =>
    | Promise<PublicationState | null | undefined>
    | PublicationState
    | null
    | undefined;
  readonly readPublication?: (revision: string) => PublicationState;
  readonly contentIdentityAt?: (
    revision: string,
  ) => Promise<{ readonly digest_content_digest: string }>;
  readonly proofAttempts?: number;
  readonly proofBaseDelayMs?: number;
  readonly sleep?: SleepFn;
  readonly now?: NowFn;
  readonly monotonic?: MonotonicNowFn;
  // One client per run, so that all its commands share one time limit.
  readonly git?: GitClient;
  readonly gitEnv?: NodeJS.ProcessEnv;
  readonly hooks?: PublisherHooks;
  readonly log?: (message: string) => void;
}

export function createPublisher(options: CreatePublisherOptions) {
  const {
    repoRoot,
    remote,
    config,
    buildPayload,
    fetchUrl,
    dispatch,
    readMainHeadPublication,
    readPublication,
    contentIdentityAt,
    proofAttempts = 6,
    proofBaseDelayMs = 10000,
    sleep = defaultSleep,
    now = defaultNow,
    monotonic,
    gitEnv = process.env,
    hooks = {},
    log = () => {},
  } = options;

  const git = options.git ?? createGit(repoRoot, { env: gitEnv });
  const branch = config.artifact_branch;
  const store = createStore({
    git,
    remote,
    branch: config.state_branch,
    site: config.site,
    now,
  });
  const consumers = config.consumers || [];

  const publicationAt =
    readPublication ||
    ((revision: string) => {
      const text = git.showFile(revision, "publication/site.json", {
        encoding: "utf8",
      });
      if (!text) {
        throw new PublisherError({
          message: `publication/site.json is missing at ${revision}`,
        });
      }
      return loadSiteConfig(text).publication;
    });

  const identityAt =
    contentIdentityAt ||
    (async (revision: string) => {
      const built = await buildPayload({ sourceRevision: revision });
      return built.contentIdentity as { readonly digest_content_digest: string };
    });

  function history(tip: string | null): Array<ArtifactHistoryEntry> {
    if (!tip) return [];
    const output = git.run([
      "log",
      "--first-parent",
      "--reverse",
      "--format=%H%x1f%B%x1e",
      tip,
    ]);
    return output
      .split("\x1e")
      .map((chunk) => chunk.trim())
      .filter(Boolean)
      .map((chunk) => {
        const [commit, body = ""] = chunk.split("\x1f");
        const trailer = (name: string) =>
          body.match(new RegExp(`^${name}: (\\S+)$`, "m"))?.[1];
        return {
          commit,
          releaseKey: trailer("Release-Key") || "",
          kind: trailer("Kind"),
          sourceRevision: trailer("Source-Revision"),
          payloadDigest: trailer("Payload-Digest"),
          proof: trailer("Proof"),
        };
      });
  }

  async function readContext(): Promise<PublisherContext> {
    const tip = git.fetchBranch(remote, branch);
    const entries = history(tip);
    const { records } = await store.read();
    return {
      tip,
      entries,
      records,
      boundary: entries.find((entry) => entry.proof === "on") || null,
    };
  }

  const recordsFor = (records: ReadonlyArray<StateRecord>, commit: string) =>
    records.filter((record) => record.release_ref === commit);

  function releaseStatus(
    records: ReadonlyArray<StateRecord>,
    entry: ArtifactHistoryEntry | undefined,
  ): ReleaseStatus {
    if (!entry) return "none";
    if (entry.proof === "off") return "pre-boundary";
    return foldReleaseStatus(records, entry.commit);
  }

  const isTerminal = (status: string) =>
    [
      "none",
      "pre-boundary",
      "serving",
      "failed-attested",
      "alias-regressed",
    ].includes(status);

  function descriptorOf(commit: string): {
    readonly bytes: Buffer;
    readonly descriptor: ReleaseDescriptor;
  } {
    const bytes = git.showFile(commit, LAYOUT.descriptor);
    if (!bytes) {
      throw new PublisherError({
        message: `${commit} has no release descriptor`,
      });
    }
    return { bytes, descriptor: parseDescriptor(bytes) };
  }

  function payloadEntriesOf(commit: string) {
    const entries = git
      .listTree(commit)
      .filter((entry) => entry.path.startsWith(LAYOUT.payloadPrefix));
    const blobs = git.readBlobs(entries.map((entry) => entry.oid));
    return entries.map((entry, index) => ({
      path: entry.path.slice(LAYOUT.payloadPrefix.length),
      sha256: sha256(blobs[index]),
      bytes: blobs[index].length,
    }));
  }

  const record = (records: ReadonlyArray<StateRecord>) =>
    store.append(() => records);

  async function prove(
    entry: Pick<ArtifactHistoryEntry, "commit" | "releaseKey">,
    attempts = proofAttempts,
    timeLimitMs?: number,
  ): Promise<ProofResult> {
    const { bytes } = descriptorOf(entry.commit);
    return proveServing({
      config,
      release: {
        releaseKey: entry.releaseKey,
        releaseRef: entry.commit,
        descriptorBytes: bytes,
        payloadEntries: payloadEntriesOf(entry.commit),
      },
      fetchUrl,
      attempts,
      baseDelayMs: proofBaseDelayMs,
      timeLimitMs,
      sleep,
      now,
      monotonic,
    });
  }

  async function recordProof(
    entry: Pick<ArtifactHistoryEntry, "commit" | "releaseKey">,
  ): Promise<ProofResult> {
    const proof = await prove(entry);
    await record([
      {
        stage: proof.ok ? "serving" : "verification-failed",
        release_key: entry.releaseKey,
        release_ref: entry.commit,
        proof,
      },
    ]);
    log(
      `${entry.releaseKey}: ${proof.ok ? "serving" : `verification failed: ${proof.failures.join("; ")}`}`,
    );
    return proof;
  }

  // ----- downstream delivery (sites with consumers) -----

  function deliveryStatuses(
    records: ReadonlyArray<StateRecord>,
    releaseKey: string,
    consumer: string,
  ): Array<string> {
    return records
      .filter(
        (r) =>
          r.stage === "delivery" &&
          r.release_key === releaseKey &&
          r.consumer === consumer,
      )
      .map((r) => String(r.status));
  }

  function lastDelivered(
    records: ReadonlyArray<StateRecord>,
    consumer: string,
  ): unknown {
    let value: unknown = null;
    for (const r of records) {
      if (r.stage === "seed" && r.consumer === consumer) {
        value = r.last_delivered;
      }
      if (
        r.stage === "delivery" &&
        r.consumer === consumer &&
        r.status === "sent"
      ) {
        value = r.digest_content_digest;
      }
    }
    return value;
  }

  async function sendBlocker(
    entry: Pick<ArtifactHistoryEntry, "commit" | "releaseKey">,
  ): Promise<string | null> {
    const tip = git.fetchBranch(remote, branch);
    if (tip !== entry.commit) return `artifact branch moved to ${tip}`;
    const mainHead = readMainHeadPublication
      ? await readMainHeadPublication()
      : null;
    if (mainHead?.mode !== "active") {
      return `main head publication is ${mainHead?.mode ?? "unknown"}`;
    }
    const proof = await prove(entry, 1, SEND_PROOF_TIME_LIMIT_MS);
    if (!proof.ok) return `release is not proved serving now: ${proof.failures[0]}`;
    return null;
  }

  async function deliver(
    ctx: PublisherContext,
    entry: Pick<ArtifactHistoryEntry, "commit" | "releaseKey">,
  ): Promise<{ readonly status: string; readonly reason?: string }> {
    if (consumers.length === 0) return { status: "no-consumers" };
    if (hooks.beforeDelivery) await hooks.beforeDelivery();
    const { descriptor } = descriptorOf(entry.commit);
    const supersedeResult = await store.append((current) => {
      const additions: Array<StateRecord> = [];
      for (const older of ctx.entries.slice(0, -1)) {
        for (const consumer of consumers) {
          const statuses = deliveryStatuses(
            current,
            older.releaseKey,
            consumer.name,
          );
          const latestStatus = statuses.at(-1);
          if (latestStatus && !TERMINAL_DELIVERY.has(latestStatus)) {
            additions.push({
              stage: "delivery",
              release_key: older.releaseKey,
              consumer: consumer.name,
              status: "superseded",
              by: entry.releaseKey,
            });
          }
        }
      }
      return additions;
    });
    let records = supersedeResult.records;

    if (descriptor.kind === "rollback") {
      await store.append((current) =>
        consumers
          .filter(
            (consumer) =>
              deliveryStatuses(current, entry.releaseKey, consumer.name).length ===
              0,
          )
          .map((consumer) => ({
            stage: "delivery",
            release_key: entry.releaseKey,
            consumer: consumer.name,
            status: "not-applicable",
          })),
      );
      return { status: "not-applicable" };
    }
    if (descriptor.publication_mode.mode !== "active") {
      return { status: "legacy-notifier" };
    }
    const mainHead = readMainHeadPublication
      ? await readMainHeadPublication()
      : null;
    if (mainHead?.mode !== "active") {
      await record([
        {
          stage: "delivery-summary",
          release_key: entry.releaseKey,
          status: "awaiting-authority",
          main_head_mode: mainHead?.mode ?? null,
        },
      ]);
      return { status: "awaiting-authority" };
    }

    const identity = descriptor.content_identity;
    const payload = {
      schema: "sentrydigest-release/v1",
      site: config.site,
      release_key: entry.releaseKey,
      release_ref: entry.commit,
      source_revision: descriptor.source_revision,
      payload_digest: descriptor.payload_digest,
      digest_content_digest: identity.digest_content_digest,
      feed_sha256: identity.feed_sha256,
      news_data_sha256: identity.news_data_sha256,
    };
    const base = { stage: "delivery", release_key: entry.releaseKey };
    let failed = false;
    for (const consumer of consumers) {
      const precheck = await store.append<"terminal" | "ineligible" | "proceed">(
        (current) => {
          const statuses = deliveryStatuses(
            current,
            entry.releaseKey,
            consumer.name,
          );
          const latestStatus = statuses.at(-1);
          if (latestStatus && TERMINAL_DELIVERY.has(latestStatus)) {
            return { append: [], value: "terminal" };
          }
          if (
            latestStatus === undefined &&
            lastDelivered(current, consumer.name) ===
              identity.digest_content_digest
          ) {
            return {
              append: [
                {
                  ...base,
                  consumer: consumer.name,
                  status: "ineligible",
                  digest_content_digest: identity.digest_content_digest,
                },
              ],
              value: "ineligible",
            };
          }
          return { append: [], value: "proceed" };
        },
      );
      records = precheck.records;
      if (precheck.value === "terminal" || precheck.value === "ineligible") {
        continue;
      }
      const latest = deliveryStatuses(records, entry.releaseKey, consumer.name).at(
        -1,
      );
      const blocker = await sendBlocker(entry);
      if (blocker) {
        await record([
          {
            stage: "delivery-summary",
            release_key: entry.releaseKey,
            release_ref: entry.commit,
            status: "held",
            reason: blocker,
          },
        ]);
        log(`${entry.releaseKey}: delivery held: ${blocker}`);
        return { status: "held", reason: blocker };
      }
      if (latest === undefined) {
        await record([{ ...base, consumer: consumer.name, status: "pending" }]);
      } else if (latest === "sending") {
        await record([{ ...base, consumer: consumer.name, status: "uncertain" }]);
      }
      await record([{ ...base, consumer: consumer.name, status: "sending" }]);
      try {
        if (!dispatch) {
          throw new PublisherError({ message: "dispatch callback is not configured" });
        }
        // A send that cannot be recorded would be sent again by the next run.
        if (git.timeLeftMs() < SEND_RECORD_RESERVE_MS) {
          throw new PublisherError({
            message: "not sent: too little Git time is left to record it",
          });
        }
        await dispatch(consumer, payload);
      } catch (error) {
        failed = true;
        await record([
          {
            ...base,
            consumer: consumer.name,
            status: "failed",
            reason: errorMessage(error),
          },
        ]);
        continue;
      }
      if (hooks.afterDispatch) await hooks.afterDispatch(consumer);
      await record([
        {
          ...base,
          consumer: consumer.name,
          status: "sent",
          digest_content_digest: identity.digest_content_digest,
        },
      ]);
    }
    const status = failed ? "partial" : "delivered";
    await record([
      { stage: "delivery-summary", release_key: entry.releaseKey, status },
    ]);
    return { status };
  }

  // ----- releases -----

  async function stagePayload(
    sourceRevision: string,
    publication: PublicationState,
  ) {
    const { payloadDir, contentIdentity } = await buildPayload({
      sourceRevision,
    });
    const entries = inventoryOfDir(payloadDir);
    const built = buildDescriptor({
      config,
      kind: "release",
      sourceRevision,
      sourceCommittedAt: new Date(git.commitDate(sourceRevision)).toISOString(),
      publicationMode: publication,
      payloadEntries: entries,
      contentIdentity,
    });
    return { ...built, payloadDir, entries };
  }

  function commitMessage(built: BuiltDescriptor, treeDigest: string): string {
    const d = built.descriptor;
    return [
      `Release ${d.site} ${d.kind} of ${d.source_revision.slice(0, 12)}`,
      "",
      `Release-Key: ${built.releaseKey}`,
      `Kind: ${d.kind}`,
      `Source-Revision: ${d.source_revision}`,
      `Payload-Digest: ${d.payload_digest}`,
      `Tree-Digest: ${treeDigest}`,
      `Proof: ${d.publication_mode.proof}`,
      "",
    ].join("\n");
  }

  async function advance(
    ctx: PublisherContext,
    built: BuiltDescriptor & { readonly payloadDir: string },
    params: { readonly sourceRevision: string },
  ): Promise<Record<string, unknown>> {
    const { sourceRevision } = params;
    const tipEntry = ctx.entries.at(-1);
    const status = releaseStatus(ctx.records, tipEntry);
    if (!isTerminal(status)) {
      await record([
        {
          stage: "held",
          release_key: built.releaseKey,
          source_revision: sourceRevision,
          tip_release_key: tipEntry?.releaseKey,
          tip_status: status,
        },
      ]);
      return {
        outcome: "held",
        release_key: built.releaseKey,
        tip_status: status,
      };
    }
    const tree = buildArtifactTree({
      payloadDir: built.payloadDir,
      descriptorBytes: built.bytes,
    });
    const commit = git.commitFiles(tree.files, {
      parent: ctx.tip,
      message: commitMessage(built, tree.treeDigest),
    });
    if (hooks.beforeArtifactPush) await hooks.beforeArtifactPush();
    if (built.descriptor.kind === "release") requireAuthorizedSource(sourceRevision);
    const tip = git.pushBranch(remote, commit, branch, ctx.tip);
    if (tip !== commit) {
      // Production serves the later release, so this one can no longer be proved.
      throw new CompareAndSetLost(`${branch} already moved on to ${tip}`);
    }
    if (hooks.afterArtifactPush) await hooks.afterArtifactPush();
    await record([
      {
        stage: "released",
        release_key: built.releaseKey,
        release_ref: commit,
        kind: built.descriptor.kind,
        source_revision: sourceRevision,
        payload_digest: built.payloadDigest,
        tree_digest: tree.treeDigest,
        proof: built.descriptor.publication_mode.proof,
      },
    ]);
    const entry = {
      commit,
      releaseKey: built.releaseKey,
      proof: built.descriptor.publication_mode.proof,
    };
    if (entry.proof === "off") {
      return {
        outcome: "released",
        release_key: built.releaseKey,
        release_ref: commit,
      };
    }
    const proof = await recordProof(entry);
    if (proof.ok) await deliver(await readContext(), entry);
    return {
      outcome: proof.ok ? "serving" : "verification-failed",
      release_key: built.releaseKey,
      release_ref: commit,
      proof,
    };
  }

  // Uses Effect.acquireRelease / Scope so rollback staging directories are
  // always removed even if extraction, descriptor validation or advance fails.
  function rollbackRelease(
    ctx: PublisherContext,
    target: ArtifactHistoryEntry,
    reason: string,
  ): Promise<Record<string, unknown>> {
    return runEffectPromise(
      withTempDir("publication-rollback-", (scratch) =>
        Effect.tryPromise({
          try: async () => {
            const top = ctx.entries.at(-1);
            const payloadDir = extractPayload(git, target.commit, scratch);
            const { descriptor } = descriptorOf(target.commit);
            const built = buildDescriptor({
              config,
              kind: "rollback",
              sourceRevision: descriptor.source_revision,
              sourceCommittedAt: descriptor.source_committed_at,
              publicationMode: descriptor.publication_mode,
              payloadEntries: inventoryOfDir(payloadDir),
              contentIdentity: descriptor.content_identity,
              rollbackOf: target.releaseKey,
              reason,
            });
            if (top && top.releaseKey === built.releaseKey) {
              return {
                outcome: "no-op",
                release_key: built.releaseKey,
                release_ref: top.commit,
              };
            }
            return await advance(
              ctx,
              { ...built, payloadDir },
              { sourceRevision: descriptor.source_revision },
            );
          },
          catch: (error) => error,
        }),
      ),
    );
  }

  type ServedProbeResult =
    | { readonly ok: true; readonly releaseKey: unknown }
    | { readonly ok: false; readonly reason: string };

  type RegressionCheckResult =
    | { readonly kind: "healthy" }
    | { readonly kind: "probe-unavailable"; readonly reason: string }
    | { readonly kind: "regressed"; readonly result: Record<string, unknown> };

  async function probeServedReleaseKey(): Promise<ServedProbeResult> {
    try {
      const response = await fetchUrl(
        `${config.origins[config.site].production}${LAYOUT.descriptor}`,
      );
      if (response.status !== 200) {
        return { ok: false, reason: `HTTP ${response.status}` };
      }
      const body = Buffer.isBuffer(response.body)
        ? response.body
        : Buffer.from(response.body ?? "");
      const parsed = JSON.parse(body.toString("utf8")) as unknown;
      if (typeof parsed !== "object" || parsed === null) {
        return { ok: false, reason: "descriptor response is not a JSON object" };
      }
      return {
        ok: true,
        releaseKey: (parsed as { release_key?: unknown }).release_key,
      };
    } catch (error) {
      return { ok: false, reason: errorMessage(error) };
    }
  }

  async function resumeTip(
    ctx: PublisherContext,
  ): Promise<Record<string, unknown>> {
    const entry = ctx.entries.at(-1);
    if (!entry) return { outcome: "none" };
    if (!recordsFor(ctx.records, entry.commit).some((r) => r.stage === "released")) {
      const recovered = await store.append((current) =>
        recordsFor(current, entry.commit).some((r) => r.stage === "released")
          ? []
          : [
              {
                stage: "released",
                release_key: entry.releaseKey,
                release_ref: entry.commit,
                kind: entry.kind,
                source_revision: entry.sourceRevision,
                payload_digest: entry.payloadDigest,
                proof: entry.proof,
                recovered: true,
              },
            ],
      );
      ctx.records = recovered.records;
    }
    const status = releaseStatus(ctx.records, entry);
    if (status === "pre-boundary" || status === "failed-attested") {
      return { outcome: status };
    }
    if (status === "alias-regressed") {
      const probed = await probeServedReleaseKey();
      const served = probed.ok ? probed.releaseKey : undefined;
      const repair = await rollbackRelease(
        await readContext(),
        entry,
        "alias-regressed",
      );
      return {
        outcome: "alias-regressed",
        ...(served !== undefined ? { served_release_key: served } : {}),
        repair,
      };
    }
    if (status === "serving") {
      if (ctx.records.some((r) => r.stage === "failed-attested")) {
        const check = await detectRegression(ctx, entry);
        if (check.kind === "regressed") return check.result;
      }
      const delivery = await deliver(ctx, entry);
      return { outcome: "serving", delivery };
    }
    const proof = await recordProof(entry);
    if (!proof.ok) return { outcome: "verification-failed", proof };
    const delivery = await deliver(await readContext(), entry);
    return { outcome: "serving", proof, delivery };
  }

  async function detectRegression(
    ctx: PublisherContext,
    entry: ArtifactHistoryEntry,
  ): Promise<RegressionCheckResult> {
    const probed = await probeServedReleaseKey();
    if (!probed.ok) {
      return { kind: "probe-unavailable", reason: probed.reason };
    }
    const served = probed.releaseKey;
    const attested = new Set(
      ctx.records
        .filter((r) => r.stage === "failed-attested")
        .map((r) => r.release_key),
    );
    if (served === entry.releaseKey || !attested.has(served)) {
      return { kind: "healthy" };
    }
    await store.append((current) =>
      releaseStatus(current, entry) === "alias-regressed"
        ? []
        : [
            {
              stage: "alias-regressed",
              release_key: entry.releaseKey,
              release_ref: entry.commit,
              served_release_key: served,
            },
          ],
    );
    const repair = await rollbackRelease(
      await readContext(),
      entry,
      "alias-regressed",
    );
    return {
      kind: "regressed",
      result: { outcome: "alias-regressed", served_release_key: served, repair },
    };
  }

  async function resume() {
    const ctx = await readContext();
    return { tip: await resumeTip(ctx) };
  }

  function advanceRetrySchedule(onRetry?: (error: unknown) => void) {
    return Schedule.recurs(MAX_ADVANCE_ATTEMPTS - 1).pipe(
      Schedule.setInputType<unknown>(),
      Schedule.while(({ input }) => isCompareAndSetLost(input)),
      Schedule.tap(({ input }) =>
        Effect.sync(() => {
          if (onRetry) onRetry(input);
        }),
      ),
    );
  }

  function requireAuthorizedSource(sourceRevision: string): PublicationState {
    const main = git.fetchBranch(remote, "main");
    if (!main || !git.isAncestor(sourceRevision, main)) {
      throw new PublisherError({ message: "source revision is outside remote main history" });
    }
    const source = publicationAt(sourceRevision);
    const current = publicationAt(main);
    if (source.mode !== "disabled" &&
        (source.mode !== current.mode || source.proof !== current.proof)) {
      throw new PublisherError({ message: "source publication policy differs from current main" });
    }
    return source;
  }

  async function publish(params: { readonly sourceRevision: string }) {
    const { sourceRevision } = params;
    if (!SHA1.test(sourceRevision || "")) {
      throw new PublisherError({
        message: "source revision must be a full commit id",
      });
    }
    git.run(["cat-file", "-e", `${sourceRevision}^{commit}`]);
    const singleAttempt = Effect.tryPromise({
      try: async () => {
        const publication = requireAuthorizedSource(sourceRevision);
        // Resuming a pending tip can record proof, roll back or notify consumers.
        // A disabled publish only validates its own source.
        if (publication.mode === "disabled") {
          const built = await stagePayload(sourceRevision, publication);
          return {
            outcome: "disabled",
            release_key: built.releaseKey,
            payload_digest: built.payloadDigest,
            tip: { outcome: "not-resumed" },
          };
        }

        const tipResult = await resumeTip(await readContext());
        const ctx = await readContext();
        let built: Awaited<ReturnType<typeof stagePayload>>;
        try {
          built = await stagePayload(sourceRevision, publication);
        } catch (error) {
          // A command that was cut off says nothing about the source.
          if (error instanceof CommandStopped) throw error;
          const reason = errorMessage(error);
          await record([
            { stage: "rejected", source_revision: sourceRevision, reason },
          ]);
          return { outcome: "rejected", reason, tip: tipResult };
        }
        const top = ctx.entries.at(-1);
        if (top && top.releaseKey === built.releaseKey) {
          return {
            outcome: "no-op",
            release_key: built.releaseKey,
            release_ref: ctx.tip,
            tip: tipResult,
          };
        }
        if (
          top &&
          top.sourceRevision &&
          top.sourceRevision !== sourceRevision &&
          git.isAncestor(sourceRevision, top.sourceRevision)
        ) {
          await record([
            {
              stage: "superseded",
              release_key: built.releaseKey,
              source_revision: sourceRevision,
              by: top.releaseKey,
            },
          ]);
          return {
            outcome: "superseded",
            release_key: built.releaseKey,
            tip: tipResult,
          };
        }
        if (ctx.boundary && publication.proof === "off") {
          const reason =
            "publication proof is off after the proof boundary; proof-off releases can no longer advance";
          await record([
            {
              stage: "rejected",
              release_key: built.releaseKey,
              source_revision: sourceRevision,
              reason,
            },
          ]);
          return { outcome: "rejected", reason, tip: tipResult };
        }
        return {
          ...(await advance(ctx, built, { sourceRevision })),
          tip: tipResult,
        };
      },
      catch: (error) => error,
    });

    return runEffectPromise(
      singleAttempt.pipe(
        Effect.retry(
          advanceRetrySchedule((error) => {
            if (isCompareAndSetLost(error)) {
              log(`artifact branch moved; re-reading (${error.message})`);
            }
          }),
        ),
        Effect.mapError((error) =>
          isCompareAndSetLost(error)
            ? new PublisherError({
                message: `${branch} kept moving; gave up after ${MAX_ADVANCE_ATTEMPTS} attempts`,
              })
            : error,
        ),
      ),
    );
  }

  async function rollback(params: {
    readonly targetReleaseKey: string;
    readonly reason: string;
  }) {
    const { targetReleaseKey, reason } = params;
    if (!reason) {
      throw new PublisherError({ message: "a rollback needs a reason" });
    }

    const singleAttempt = Effect.tryPromise({
      try: async () => {
        const ctx = await readContext();
        await resumeTip(ctx);
        const fresh = await readContext();
        const candidates = fresh.entries.filter(
          (entry) => entry.releaseKey === targetReleaseKey,
        );
        if (candidates.length === 0) {
          throw new PublisherError({
            message: `release ${targetReleaseKey} is not on the artifact branch`,
          });
        }
        if (candidates.some((entry) => entry.proof !== "on")) {
          throw new PublisherError({
            message: `release ${targetReleaseKey} is pre-boundary and cannot be a rollback target`,
          });
        }
        const proved = (entry: ArtifactHistoryEntry) => {
          const everServed = recordsFor(fresh.records, entry.commit).some(
            (record) => record.stage === "serving",
          );
          const currentStatus = releaseStatus(fresh.records, entry);
          return (
            everServed &&
            currentStatus !== "failed-attested" &&
            currentStatus !== "verification-failed"
          );
        };
        const target = candidates.findLast(proved);
        if (!target) {
          throw new PublisherError({
            message: `release ${targetReleaseKey} was never proved serving and cannot be a rollback target`,
          });
        }
        return await rollbackRelease(fresh, target, reason);
      },
      catch: (error) => error,
    });

    return runEffectPromise(
      singleAttempt.pipe(
        Effect.retry(advanceRetrySchedule()),
        Effect.mapError((error) =>
          isCompareAndSetLost(error)
            ? new PublisherError({
                message: `${branch} kept moving; gave up after ${MAX_ADVANCE_ATTEMPTS} attempts`,
              })
            : error,
        ),
      ),
    );
  }

  async function resolve(params: {
    readonly releaseKey: string;
    readonly attestation: string;
  }) {
    const { releaseKey, attestation } = params;
    if (!attestation || !String(attestation).trim()) {
      throw new PublisherError({
        message: "an operator attestation is required",
      });
    }
    const ctx = await readContext();
    const top = ctx.entries.at(-1);
    if (!top || top.releaseKey !== releaseKey) {
      throw new PublisherError({
        message: `release ${releaseKey} is not the artifact tip`,
      });
    }
    await store.append(async (current) => {
      if (hooks.beforeResolve) await hooks.beforeResolve();
      const liveStatus = releaseStatus(current, top);
      if (!["released", "verification-failed", "unrecorded"].includes(liveStatus)) {
        throw new PublisherError({
          message: `release ${releaseKey} is ${liveStatus}; only an unproved tip can be attested as failed`,
        });
      }
      return [
        {
          stage: "failed-attested",
          release_key: releaseKey,
          release_ref: top.commit,
          attestation: String(attestation),
        },
      ];
    });
    return { outcome: "failed-attested", release_key: releaseKey };
  }

  async function seed(params: {
    readonly consumers: Record<string, string>;
    readonly attestation: string;
  }) {
    const { consumers: seeds, attestation } = params;
    if (!attestation || !String(attestation).trim()) {
      throw new PublisherError({
        message: "an attestation of the legacy dispatch history is required",
      });
    }
    const additions: Array<StateRecord> = [];
    for (const [name, revision] of Object.entries(seeds || {})) {
      if (!consumers.some((consumer) => consumer.name === name)) {
        throw new PublisherError({
          message: `${name} is not a configured consumer`,
        });
      }
      if (revision === "none") {
        additions.push({
          stage: "seed",
          consumer: name,
          last_delivered: null,
          digest_revision: null,
          attestation,
        });
      } else {
        if (!SHA1.test(revision)) {
          throw new PublisherError({
            message: `seed revision for ${name} must be a full commit id or none`,
          });
        }
        const identity = await identityAt(revision);
        additions.push({
          stage: "seed",
          consumer: name,
          last_delivered: identity.digest_content_digest,
          digest_revision: revision,
          attestation,
        });
      }
    }
    if (additions.length === 0) {
      throw new PublisherError({ message: "no consumers to seed" });
    }
    await record(additions);
    return {
      outcome: "seeded",
      consumers: additions.map((a) => a.consumer as string),
    };
  }

  async function readState() {
    const { records } = await store.read();
    return { records, tip: git.fetchBranch(remote, branch) };
  }

  return { publish, readState, resolve, resume, rollback, seed };
}
