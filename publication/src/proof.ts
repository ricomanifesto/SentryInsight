import { Clock, Effect, Predicate, Schema } from "effect";

import {
  InventoryEntry,
  InventoryFileEntry,
  inventoryDigest,
  parseInventory,
  sha256,
} from "./canonical";
import type { SiteConfig } from "./config";
import { errorMessage } from "./errors";
import { LAYOUT } from "./release";
import {
  ResponseHeaders,
  TimeLimit,
  headerOf,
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

// One check of a release, waits included. The six attempts wait 310 seconds in
// total, which leaves room for every file on the largest site. A publishing job
// can run two of these checks and still finish within its own limit.
export const PROOF_TIME_LIMIT_MS = 600_000;
// The single attempt before each downstream send, up to four in one job.
export const SEND_PROOF_TIME_LIMIT_MS = 120_000;

// These ask the client to slow down even without a Retry-After header.
const SLOW_DOWN_STATUSES = new Set([429, 503]);

const RECORDED_HEADERS = [
  "content-type",
  "cache-control",
  "x-robots-tag",
  "etag",
  "age",
  "location",
] as const;

export const BuildReceiptSchema = Schema.Struct({
  schema_version: Schema.Literal(1),
  repository: Schema.String,
  git_ref: Schema.String,
  git_commit_sha: Schema.String,
  environment: Schema.String,
  production_host: Schema.String,
  release_key: Schema.String,
});

export type BuildReceipt = typeof BuildReceiptSchema["Type"];

export interface FetchResponse {
  readonly status: number;
  readonly headers?: ResponseHeaders;
  readonly body?: Buffer | Uint8Array | string;
}

export type FetchUrlFn = (
  url: string,
  options?: { readonly timeoutMs?: number },
) => Promise<FetchResponse>;

export interface ProofReleaseInput {
  readonly releaseKey: string;
  readonly releaseRef: string;
  readonly descriptorBytes: Buffer | Uint8Array;
  readonly payloadEntries: ReadonlyArray<InventoryFileEntry | InventoryEntry>;
}

export interface ProofSampleRecord {
  readonly path: string;
  readonly url?: string;
  readonly status: number;
  readonly ok: boolean;
  readonly headers: Record<string, string>;
}

export interface ProofAbsentRecord {
  readonly path: string;
  readonly status: number;
}

export interface ProofAttemptRecord {
  samples: Array<ProofSampleRecord>;
  absent: Array<ProofAbsentRecord>;
  listing_digest?: string;
  served_release_key?: string | null;
  receipt?: Record<string, unknown>;
  served_digest?: string;
  served_file_count?: number;
}

export interface ProofResult extends ProofAttemptRecord {
  readonly ok: boolean;
  readonly failures: Array<string>;
  readonly origin: string;
  readonly tls: boolean;
  readonly checked_at: string;
}

class ProofAttemptUnsatisfied {
  readonly _tag = "ProofAttemptUnsatisfied" as const;
  constructor(
    readonly failures: Array<string>,
    readonly record: ProofAttemptRecord,
    readonly retryAfterMs: number,
  ) {}
}

// What the origin asked for during one attempt.
interface OriginPace {
  retryAfterMs: number;
  slowDown: boolean;
}

export function urlFor(origin: string, relativePath: string): string {
  if (relativePath === "index.html") return origin;
  if (relativePath.endsWith("/index.html")) {
    return `${origin}${relativePath.slice(0, -"index.html".length)}`;
  }
  return `${origin}${relativePath}`;
}

export function samplePaths(
  config: Readonly<SiteConfig>,
  payloadEntries: ReadonlyArray<Pick<InventoryEntry, "path">>,
): Array<string> {
  const samples = config.proof_samples;
  const archive = new RegExp(samples.dated_archive);
  const dated = payloadEntries
    .map((entry) => entry.path)
    .filter((p) => archive.test(p))
    .sort();
  return [
    "index.html",
    samples.machine_endpoint,
    dated.at(-1),
    samples.sitemap,
    samples.asset,
  ].filter((value): value is string => Boolean(value));
}

const limitReached = (limit: TimeLimit) =>
  `live check reached its ${limit.limitMs / 1000}-second limit`;

async function attemptProof(params: {
  readonly config: Readonly<SiteConfig>;
  readonly release: ProofReleaseInput;
  readonly fetchUrl: FetchUrlFn;
  readonly limit: TimeLimit;
  readonly pace: OriginPace;
  readonly nowMs: () => number;
}): Promise<{ readonly failures: Array<string>; readonly record: ProofAttemptRecord }> {
  const { config, release, fetchUrl, limit, pace, nowMs } = params;
  const origin = config.origins[config.site].production;
  const failures: Array<string> = [];
  const record: ProofAttemptRecord = { samples: [], absent: [] };

  const get = async (url: string, expectedStatus = 200) => {
    const response = await fetchUrl(url, { timeoutMs: requestTimeoutMs(limit) });
    const wait = requestedWaitMs(response, nowMs());
    pace.retryAfterMs = Math.max(pace.retryAfterMs, wait);
    if (
      response.status !== expectedStatus &&
      (wait > 0 || SLOW_DOWN_STATUSES.has(response.status))
    ) {
      pace.slowDown = true;
    }
    const body = Buffer.isBuffer(response.body)
      ? response.body
      : Buffer.from(response.body ?? "");
    const headers: Record<string, string> = {};
    for (const name of RECORDED_HEADERS) {
      const value = headerOf(response.headers, name);
      if (value !== undefined) headers[name] = value;
    }
    return { status: response.status, body, headers };
  };

  const listingResponse = await get(`${origin}${LAYOUT.listing}`);
  if (listingResponse.status !== 200) {
    failures.push(`listing returned ${listingResponse.status}`);
    return { failures, record };
  }
  let listing: Array<InventoryEntry>;
  try {
    listing = parseInventory(listingResponse.body);
  } catch (error) {
    failures.push(`listing is malformed: ${errorMessage(error)}`);
    return { failures, record };
  }
  record.listing_digest = sha256(listingResponse.body);
  const listed = new Map(listing.map((entry) => [entry.path, entry.sha256]));

  const expected = new Map(
    release.payloadEntries.map((entry) => [entry.path, entry.sha256]),
  );
  expected.set(LAYOUT.descriptor, sha256(release.descriptorBytes));
  for (const [relativePath, digest] of expected) {
    if (!listed.has(relativePath)) {
      failures.push(`listing is missing ${relativePath}`);
    } else if (listed.get(relativePath) !== digest) {
      failures.push(`listing hash for ${relativePath} differs from the release`);
    }
  }
  for (const relativePath of listed.keys()) {
    if (!expected.has(relativePath) && relativePath !== LAYOUT.receipt) {
      failures.push(`listing has unexpected served file ${relativePath}`);
    }
  }
  if (!listed.has(LAYOUT.receipt)) {
    failures.push("listing has no build receipt");
  }

  const descriptorResponse = await get(`${origin}${LAYOUT.descriptor}`);
  if (pace.slowDown) {
    failures.push(`descriptor returned ${descriptorResponse.status}`);
    return { failures, record };
  }
  try {
    const parsed = JSON.parse(descriptorResponse.body.toString("utf8")) as {
      release_key?: unknown;
    };
    record.served_release_key =
      typeof parsed?.release_key === "string" ? parsed.release_key : undefined;
  } catch {
    record.served_release_key = null;
  }
  if (
    descriptorResponse.status !== 200 ||
    !descriptorResponse.body.equals(Buffer.from(release.descriptorBytes))
  ) {
    failures.push(
      `served descriptor differs from the release descriptor (served release ${record.served_release_key ?? "unknown"})`,
    );
  }

  const receiptResponse = await get(`${origin}${LAYOUT.receipt}`);
  if (pace.slowDown) {
    failures.push(`build receipt returned ${receiptResponse.status}`);
    return { failures, record };
  }
  if (
    receiptResponse.status !== 200 ||
    sha256(receiptResponse.body) !== listed.get(LAYOUT.receipt)
  ) {
    failures.push("build receipt does not match its listing line");
  } else {
    let receipt: Record<string, unknown> = {};
    try {
      const parsed = JSON.parse(receiptResponse.body.toString("utf8")) as unknown;
      if (Predicate.isObject(parsed)) {
        receipt = parsed as Record<string, unknown>;
      } else {
        failures.push("build receipt is not valid JSON");
      }
    } catch {
      failures.push("build receipt is not valid JSON");
    }
    const checks: Record<string, string> = {
      release_key: release.releaseKey,
      git_commit_sha: release.releaseRef,
      git_ref: config.artifact_branch,
      repository: config.repository,
      environment: "production",
      production_host: new URL(origin).host,
    };
    for (const [field, value] of Object.entries(checks)) {
      if (receipt[field] !== value) {
        failures.push(
          `build receipt ${field} is ${JSON.stringify(receipt[field])}, expected ${value}`,
        );
      }
    }
    record.receipt = receipt;
  }

  // The inventory describes the intended files. Verify served bytes for every
  // path while retaining only representative successes in the durable record.
  const samples = new Set(samplePaths(config, release.payloadEntries));
  const entries = release.payloadEntries;
  for (let offset = 0; failures.length === 0 && offset < entries.length; offset += 6) {
    // Wait for the whole batch, so the longest wait it asks for is known.
    const checked = await Promise.allSettled(entries.slice(offset, offset + 6).map(async (entry) => {
      const url = urlFor(origin, entry.path);
      const { status, headers, body } = await get(url);
      const ok = status === 200 && sha256(body) === entry.sha256;
      return { path: entry.path, url, status, headers, ok };
    }));
    for (const settled of checked) {
      if (settled.status === "rejected") throw settled.reason;
      const result = settled.value;
      if (!result.ok) {
        failures.push(`served ${result.path} returned ${result.status} with bytes that do not match the release`);
      }
      if (!result.ok || samples.has(result.path)) record.samples.push(result);
    }
  }
  record.samples.push(
    {
      path: LAYOUT.listing,
      status: 200,
      ok: true,
      headers: listingResponse.headers,
    },
    {
      path: LAYOUT.descriptor,
      status: descriptorResponse.status,
      ok: descriptorResponse.status === 200,
      headers: descriptorResponse.headers,
    },
  );

  for (const relativePath of [LAYOUT.adapter, LAYOUT.providerConfig]) {
    if (pace.slowDown) break;
    const response = await get(`${origin}${relativePath}`, 404);
    record.absent.push({ path: relativePath, status: response.status });
    if (response.status !== 404) {
      failures.push(
        `${relativePath} must not be served (status ${response.status})`,
      );
    }
  }

  // An answer that arrives after the limit does not prove the release.
  if (failures.length === 0 && limit.remainingMs() <= 0) {
    failures.push(limitReached(limit));
  }
  if (failures.length === 0) {
    const served: Array<InventoryEntry> = [
      ...listing,
      { path: LAYOUT.listing, sha256: record.listing_digest! },
    ];
    record.served_digest = inventoryDigest(served);
    record.served_file_count = served.length;
  }
  return { failures, record };
}

export interface ProveServingOptions {
  readonly config: Readonly<SiteConfig>;
  readonly release: ProofReleaseInput;
  readonly fetchUrl: FetchUrlFn;
  readonly attempts?: number;
  readonly baseDelayMs?: number;
  readonly timeLimitMs?: number;
  readonly sleep?: SleepFn;
  readonly now?: NowFn;
  readonly monotonic?: MonotonicNowFn;
}

export function proveServingEffect(
  options: ProveServingOptions,
): Effect.Effect<ProofResult> {
  const {
    config,
    release,
    fetchUrl,
    attempts = 6,
    baseDelayMs = 10000,
    timeLimitMs = PROOF_TIME_LIMIT_MS,
    sleep = defaultSleep,
    now = defaultNow,
    monotonic,
  } = options;

  const program = Effect.gen(function*() {
    const clock = yield* Clock.Clock;
    const limit = yield* startTimeLimit(timeLimitMs);
    let started = 0;
    const result =
      attempts <= 0
        ? {
            failures: ["no proof attempt ran"],
            record: { samples: [], absent: [] } as ProofAttemptRecord,
          }
        : yield* Effect.suspend(() => {
            started += 1;
            const pace: OriginPace = { retryAfterMs: 0, slowDown: false };
            return Effect.tryPromise({
              try: () =>
                attemptProof({
                  config,
                  release,
                  fetchUrl,
                  limit,
                  pace,
                  nowMs: () => clock.currentTimeMillisUnsafe(),
                }),
              catch: (error) =>
                new ProofAttemptUnsatisfied(
                  [
                    limit.remainingMs() <= 0
                      ? limitReached(limit)
                      : `origin request failed: ${errorMessage(error)}`,
                  ],
                  { samples: [], absent: [] },
                  pace.retryAfterMs,
                ),
            }).pipe(
              Effect.flatMap((outcome) =>
                outcome.failures.length === 0
                  ? Effect.succeed(outcome)
                  : Effect.fail(
                      new ProofAttemptUnsatisfied(
                        outcome.failures,
                        outcome.record,
                        pace.retryAfterMs,
                      ),
                    ),
              ),
            );
          }).pipe(
            Effect.retry(
              retryWithin(limit, {
                retries: attempts - 1,
                backoffMs: (attempt) => baseDelayMs * 2 ** (attempt - 1),
              }),
            ),
            Effect.catchTag("ProofAttemptUnsatisfied", (failed) =>
              Effect.succeed({
                failures:
                  started < attempts && !failed.failures.includes(limitReached(limit))
                    ? [
                        `live check stopped after attempt ${started} of ${attempts}: the next wait does not fit its ${timeLimitMs / 1000}-second limit`,
                        ...failed.failures,
                      ]
                    : failed.failures,
                record: failed.record,
              }),
            ),
          );

    const origin = config.origins[config.site].production;
    return {
      ok: result.failures.length === 0,
      failures: result.failures,
      origin,
      tls: new URL(origin).protocol === "https:",
      checked_at: now().toISOString(),
      ...result.record,
    };
  });

  return withClock(program, { now, sleep, monotonic });
}

export function proveServing(options: ProveServingOptions): Promise<ProofResult> {
  return runEffectPromise(proveServingEffect(options));
}
