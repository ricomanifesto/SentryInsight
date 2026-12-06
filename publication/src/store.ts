import { Effect, Schedule, Schema } from "effect";

import { Sha256HexSchema, canonicalJson, sha256 } from "./canonical";
import { StoreError, isCompareAndSetLost } from "./errors";
import type { GitClient } from "./git";
import { NowFn, defaultNow, runEffectPromise } from "./runtime";

export const STATE_FILE = "state.json";
export const MAX_ATTEMPTS = 8;
export const DEFAULT_MAX_TAIL_RECORDS = 200;
export const SEGMENT_PATH_PATTERN = /^segments\/[0-9]{6}\.json$/;
const MAX_SEGMENT_INDEX = 999_999;
const INITIALIZED = "admission_store_initialized";
const INITIALIZED_GUARD = canonicalJson({ git: { deploymentEnabled: false } });

const PositiveIntSchema = Schema.Int.check(Schema.isGreaterThanOrEqualTo(1));

export const StateRecordSchema = Schema.Record(Schema.String, Schema.Unknown);

export const StateSegmentPointerSchema = Schema.Struct({
  path: Schema.String.check(Schema.isPattern(SEGMENT_PATH_PATTERN)),
  count: PositiveIntSchema,
  sha256: Sha256HexSchema,
});

export const StateSegmentFileSchema = Schema.Struct({
  schema_version: Schema.Literal(1),
  site: Schema.String,
  segment: PositiveIntSchema,
  records: Schema.Array(StateRecordSchema),
});

export const StateDocumentV1Schema = Schema.Struct({
  schema_version: Schema.Literal(1),
  site: Schema.String,
  records: Schema.Array(StateRecordSchema),
});

export const StateDocumentV2Schema = Schema.Struct({
  schema_version: Schema.Literal(2),
  site: Schema.String,
  segments: Schema.Array(StateSegmentPointerSchema),
  records: Schema.Array(StateRecordSchema),
});

export const StateDocumentSchema = Schema.Union([
  StateDocumentV1Schema,
  StateDocumentV2Schema,
]);

export type StateRecord = Record<string, unknown>;
export type StateSegmentPointer = typeof StateSegmentPointerSchema["Type"];
export type StateSegmentFile = typeof StateSegmentFileSchema["Type"];
export type StateDocument = typeof StateDocumentSchema["Type"];

const decodeStateDocument = Schema.decodeUnknownEffect(StateDocumentSchema);
const decodeStateSegmentFile = Schema.decodeUnknownEffect(StateSegmentFileSchema);

export type StoreGit = Pick<
  GitClient,
  "fetchBranch" | "showFile" | "commitFiles" | "pushBranch"
> &
  Partial<Pick<GitClient, "listTree" | "readBlobs">>;

export type AppendDecision<T = unknown> =
  | ReadonlyArray<StateRecord>
  | {
      readonly append?: ReadonlyArray<StateRecord>;
      readonly value?: T;
    };

export interface Store {
  read(): Promise<{ readonly tip: string | null; readonly records: Array<StateRecord> }>;
  append<T = unknown>(
    decide: (records: Array<StateRecord>) => AppendDecision<T> | Promise<AppendDecision<T>>,
  ): Promise<{
    readonly records: Array<StateRecord>;
    readonly value: T | undefined;
    readonly appended: Array<StateRecord>;
  }>;
}

export interface CreateStoreOptions {
  readonly git: StoreGit;
  readonly remote: string;
  readonly branch: string;
  readonly site: string;
  readonly now?: NowFn;
  readonly message?: string;
  readonly maxTailRecords?: number;
}

interface StoreSnapshot {
  readonly tip: string | null;
  readonly segments: ReadonlyArray<StateSegmentPointer>;
  readonly segmentBuffers: ReadonlyMap<string, Buffer>;
  readonly segmentRecords: ReadonlyArray<StateRecord>;
  readonly tailRecords: ReadonlyArray<StateRecord>;
}

const segmentPathEffect = Effect.fnUntraced(function*(
  index: number,
): Effect.fn.Return<string, StoreError> {
  if (!Number.isSafeInteger(index) || index < 1 || index > MAX_SEGMENT_INDEX) {
    return yield* new StoreError({
      message: `segment index ${index} is out of supported range 1..${MAX_SEGMENT_INDEX}`,
    });
  }
  return `segments/${String(index).padStart(6, "0")}.json`;
});

function buildStateFiles(params: {
  readonly site: string;
  readonly segments: ReadonlyArray<StateSegmentPointer>;
  readonly tailRecords: ReadonlyArray<StateRecord>;
  readonly existingSegmentBuffers: ReadonlyMap<string, Buffer>;
  readonly newSegmentBuffers: ReadonlyMap<string, Buffer>;
  readonly existingGuard: Buffer | null;
  readonly hasInitialized: boolean;
  readonly inheritFromTip: boolean;
}): Map<string, Buffer> {
  const {
    site,
    segments,
    tailRecords,
    existingSegmentBuffers,
    newSegmentBuffers,
    existingGuard,
    hasInitialized,
    inheritFromTip,
  } = params;
  const document =
    segments.length === 0
      ? { schema_version: 1 as const, site, records: tailRecords }
      : { schema_version: 2 as const, site, segments, records: tailRecords };
  const files = new Map<string, Buffer>([
    [STATE_FILE, Buffer.from(canonicalJson(document))],
  ]);

  if (inheritFromTip) {
    // Unchanged segments and an existing vercel.json are inherited directly by
    // OID from the parent commit tree; write only newly sealed segments and a
    // freshly required hosting guard.
    for (const [segPath, segBytes] of newSegmentBuffers) {
      files.set(segPath, segBytes);
    }
    if (!existingGuard && hasInitialized) {
      files.set("vercel.json", Buffer.from(INITIALIZED_GUARD));
    }
  } else {
    // Full-tree commit (initial branch commit or in-memory StoreGit double):
    // include every live segment and preserve/create the hosting guard.
    for (const [segPath, segBytes] of existingSegmentBuffers) {
      files.set(segPath, segBytes);
    }
    for (const [segPath, segBytes] of newSegmentBuffers) {
      files.set(segPath, segBytes);
    }
    if (existingGuard) {
      files.set("vercel.json", existingGuard);
    } else if (hasInitialized) {
      files.set("vercel.json", Buffer.from(INITIALIZED_GUARD));
    }
  }
  return files;
}

export function createStore(options: CreateStoreOptions): Store {
  const {
    git,
    remote,
    branch,
    site,
    now = defaultNow,
    message = "Record publication state",
    maxTailRecords = DEFAULT_MAX_TAIL_RECORDS,
  } = options;

  if (
    typeof maxTailRecords !== "number" ||
    !Number.isSafeInteger(maxTailRecords) ||
    maxTailRecords < 1
  ) {
    throw new StoreError({
      message: `maxTailRecords must be a positive integer (got ${String(options.maxTailRecords)})`,
    });
  }

  const supportsBatchedTree =
    typeof git.listTree === "function" && typeof git.readBlobs === "function";

  const readSegmentBlobsEffect = Effect.fnUntraced(function*(
    tip: string,
    segments: ReadonlyArray<StateSegmentPointer>,
  ): Effect.fn.Return<Array<Buffer>, unknown> {
    if (segments.length === 0) return [];
    if (supportsBatchedTree) {
      const treeEntries = yield* Effect.try({
        try: () => git.listTree!(tip),
        catch: (error) => error,
      });
      const blobOidByPath = new Map<string, string>();
      for (const entry of treeEntries) {
        if (entry.type === "blob") {
          blobOidByPath.set(entry.path, entry.oid);
        }
      }
      const oids: Array<string> = [];
      for (const segment of segments) {
        const oid = blobOidByPath.get(segment.path);
        if (!oid) {
          return yield* new StoreError({
            message: `${branch} is missing segment ${segment.path}`,
          });
        }
        oids.push(oid);
      }
      const blobs = yield* Effect.try({
        try: () => git.readBlobs!(oids),
        catch: (error) => error,
      });
      if (blobs.length !== segments.length) {
        return yield* new StoreError({
          message: `${branch} returned ${blobs.length} segment blobs (expected ${segments.length})`,
        });
      }
      return blobs;
    }

    const blobs: Array<Buffer> = [];
    for (const segment of segments) {
      const segBytes = yield* Effect.try({
        try: () => git.showFile(tip, segment.path),
        catch: (error) => error,
      });
      if (!segBytes) {
        return yield* new StoreError({
          message: `${branch} is missing segment ${segment.path}`,
        });
      }
      blobs.push(segBytes);
    }
    return blobs;
  });

  const readSnapshotEffect = Effect.fnUntraced(function*(): Effect.fn.Return<
    StoreSnapshot,
    unknown
  > {
    const tip = yield* Effect.try({
      try: () => git.fetchBranch(remote, branch),
      catch: (error) => error,
    });
    if (!tip) {
      return {
        tip: null,
        segments: [],
        segmentBuffers: new Map(),
        segmentRecords: [],
        tailRecords: [],
      };
    }
    const bytes = yield* Effect.try({
      try: () => git.showFile(tip, STATE_FILE),
      catch: (error) => error,
    });
    if (!bytes) {
      return yield* new StoreError({ message: `${branch} has no ${STATE_FILE}` });
    }
    const parsed = yield* Effect.try({
      try: () => JSON.parse(bytes.toString("utf8")) as unknown,
      catch: () =>
        new StoreError({
          message: `${branch} ${STATE_FILE} is not valid JSON`,
        }),
    });
    const state = yield* decodeStateDocument(parsed).pipe(
      Effect.mapError(
        () =>
          new StoreError({
            message: `${branch} does not hold ${site} publication state`,
          }),
      ),
    );
    if (state.site !== site) {
      return yield* new StoreError({
        message: `${branch} does not hold ${site} publication state`,
      });
    }

    const segments: ReadonlyArray<StateSegmentPointer> =
      state.schema_version === 2 ? state.segments : [];
    const tailRecords = state.records.map((record) => ({ ...record }));

    if (segments.length === 0) {
      return {
        tip,
        segments: [],
        segmentBuffers: new Map(),
        segmentRecords: [],
        tailRecords,
      };
    }

    for (let index = 0; index < segments.length; index += 1) {
      const expectedPath = yield* segmentPathEffect(index + 1);
      if (segments[index].path !== expectedPath) {
        return yield* new StoreError({
          message: `${branch} segment ${index + 1} has unexpected path ${segments[index].path} (expected ${expectedPath})`,
        });
      }
    }

    const rawBlobs = yield* readSegmentBlobsEffect(tip, segments);
    const segmentBuffers = new Map<string, Buffer>();
    const segmentRecords: Array<StateRecord> = [];

    for (let index = 0; index < segments.length; index += 1) {
      const pointer = segments[index];
      const expectedIndex = index + 1;
      const rawBytes = rawBlobs[index];
      const actualSha = sha256(rawBytes);
      if (actualSha !== pointer.sha256) {
        return yield* new StoreError({
          message: `${branch} segment ${pointer.path} sha256 mismatch (expected ${pointer.sha256}, got ${actualSha})`,
        });
      }
      const parsedSegment = yield* Effect.try({
        try: () => JSON.parse(rawBytes.toString("utf8")) as unknown,
        catch: () =>
          new StoreError({
            message: `${branch} segment ${pointer.path} is not valid JSON`,
          }),
      });
      const decoded = yield* decodeStateSegmentFile(parsedSegment).pipe(
        Effect.mapError(
          () =>
            new StoreError({
              message: `${branch} segment ${pointer.path} does not match segment schema`,
            }),
        ),
      );
      if (decoded.site !== site) {
        return yield* new StoreError({
          message: `${branch} segment ${pointer.path} does not hold ${site} publication state`,
        });
      }
      if (decoded.segment !== expectedIndex) {
        return yield* new StoreError({
          message: `${branch} segment ${pointer.path} has segment number ${decoded.segment} (expected ${expectedIndex})`,
        });
      }
      if (decoded.records.length !== pointer.count) {
        return yield* new StoreError({
          message: `${branch} segment ${pointer.path} record count ${decoded.records.length} does not match pointer count ${pointer.count}`,
        });
      }
      segmentBuffers.set(pointer.path, rawBytes);
      for (const record of decoded.records) {
        segmentRecords.push({ ...record });
      }
    }

    return {
      tip,
      segments,
      segmentBuffers,
      segmentRecords,
      tailRecords,
    };
  });

  const readEffect = Effect.fnUntraced(function*(): Effect.fn.Return<
    { readonly tip: string | null; readonly records: Array<StateRecord> },
    unknown
  > {
    const snapshot = yield* readSnapshotEffect();
    return {
      tip: snapshot.tip,
      records: [
        ...snapshot.segmentRecords.map((record) => ({ ...record })),
        ...snapshot.tailRecords.map((record) => ({ ...record })),
      ],
    };
  });

  const casRetrySchedule = Schedule.recurs(MAX_ATTEMPTS - 1).pipe(
    Schedule.setInputType<unknown>(),
    Schedule.while(({ input }) => isCompareAndSetLost(input)),
  );

  function appendEffect<T = unknown>(
    decide: (records: Array<StateRecord>) => AppendDecision<T> | Promise<AppendDecision<T>>,
  ): Effect.Effect<
    {
      readonly records: Array<StateRecord>;
      readonly value: T | undefined;
      readonly appended: Array<StateRecord>;
    },
    unknown
  > {
    const singleAttempt = Effect.gen(function*() {
      const snapshot = yield* readSnapshotEffect();
      const recordsForDecision = [
        ...snapshot.segmentRecords.map((record) => ({ ...record })),
        ...snapshot.tailRecords.map((record) => ({ ...record })),
      ];
      const decision = yield* Effect.tryPromise({
        try: () => Promise.resolve(decide(recordsForDecision)),
        catch: (error) => error,
      });
      const additions = Array.isArray(decision)
        ? decision
        : (decision as { readonly append?: ReadonlyArray<StateRecord> }).append || [];
      const value = Array.isArray(decision)
        ? undefined
        : (decision as { readonly value?: T }).value;
      if (additions.length === 0) {
        return {
          records: [
            ...snapshot.segmentRecords.map((record) => ({ ...record })),
            ...snapshot.tailRecords.map((record) => ({ ...record })),
          ],
          value,
          appended: [] as Array<StateRecord>,
        };
      }
      const at = now().toISOString();
      const stamped = additions.map((record) => ({ ...record, at }));

      // Already-sealed segments are immutable; only the hot tail is chunked
      // when its length strictly exceeds maxTailRecords.
      const nextSegments: Array<StateSegmentPointer> = [...snapshot.segments];
      const newSegmentBuffers = new Map<string, Buffer>();
      const nextTail: Array<StateRecord> = [...snapshot.tailRecords, ...stamped];

      while (nextTail.length > maxTailRecords) {
        const chunk = nextTail.splice(0, maxTailRecords);
        const segmentIndex = nextSegments.length + 1;
        const segPath = yield* segmentPathEffect(segmentIndex);
        const segBytes = Buffer.from(
          canonicalJson({
            schema_version: 1,
            site,
            segment: segmentIndex,
            records: chunk,
          }),
        );
        nextSegments.push({
          path: segPath,
          count: chunk.length,
          sha256: sha256(segBytes),
        });
        newSegmentBuffers.set(segPath, segBytes);
      }

      const nextRecords = [
        ...snapshot.segmentRecords,
        ...snapshot.tailRecords,
        ...stamped,
      ];
      const hasInitialized = nextRecords.some((row) => row?.stage === INITIALIZED);
      const existingGuard = snapshot.tip
        ? yield* Effect.try({
            try: () => git.showFile(snapshot.tip!, "vercel.json"),
            catch: (error) => error,
          })
        : null;

      const inheritFromTip = supportsBatchedTree && snapshot.tip !== null;
      const files = buildStateFiles({
        site,
        segments: nextSegments,
        tailRecords: nextTail,
        existingSegmentBuffers: snapshot.segmentBuffers,
        newSegmentBuffers,
        existingGuard,
        hasInitialized,
        inheritFromTip,
      });

      const commit = yield* Effect.try({
        try: () =>
          git.commitFiles(files, {
            parent: snapshot.tip,
            ...(inheritFromTip ? { inheritFromCommit: snapshot.tip } : {}),
            message,
          }),
        catch: (error) => error,
      });
      yield* Effect.try({
        try: () => git.pushBranch(remote, commit, branch, snapshot.tip),
        catch: (error) => error,
      });
      return {
        records: nextRecords.map((record) => ({ ...record })),
        value,
        appended: stamped.map((record) => ({ ...record })),
      };
    });

    return singleAttempt.pipe(
      Effect.retry(casRetrySchedule),
      Effect.mapError((error) =>
        isCompareAndSetLost(error)
          ? new StoreError({
              message: `${branch} kept moving; gave up after ${MAX_ATTEMPTS} compare-and-set attempts`,
            })
          : error,
      ),
    );
  }

  return {
    read: () => runEffectPromise(readEffect()),
    append: <T = unknown>(
      decide: (records: Array<StateRecord>) => AppendDecision<T> | Promise<AppendDecision<T>>,
    ) => runEffectPromise(appendEffect(decide)),
  };
}
