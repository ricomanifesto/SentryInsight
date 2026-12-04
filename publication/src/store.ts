import { Effect, Schedule, Schema } from "effect";

import { canonicalJson } from "./canonical";
import { StoreError, isCompareAndSetLost } from "./errors";
import type { GitClient } from "./git";
import { NowFn, defaultNow, runEffectPromise } from "./runtime";

export const STATE_FILE = "state.json";
export const MAX_ATTEMPTS = 8;
const INITIALIZED = "admission_store_initialized";
const INITIALIZED_GUARD = canonicalJson({ git: { deploymentEnabled: false } });

export const StateRecordSchema = Schema.Record(Schema.String, Schema.Unknown);
export const StateDocumentSchema = Schema.Struct({
  schema_version: Schema.Literal(1),
  site: Schema.String,
  records: Schema.Array(StateRecordSchema),
});

export type StateRecord = Record<string, unknown>;
export type StateDocument = typeof StateDocumentSchema["Type"];

const decodeStateDocument = Schema.decodeUnknownEffect(StateDocumentSchema);

export type StoreGit = Pick<
  GitClient,
  "fetchBranch" | "showFile" | "commitFiles" | "pushBranch"
>;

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

function stateFiles(
  site: string,
  records: ReadonlyArray<StateRecord>,
  existingGuard: Buffer | null = null,
): Map<string, Buffer> {
  const files = new Map<string, Buffer>([
    [
      STATE_FILE,
      Buffer.from(canonicalJson({ schema_version: 1, site, records })),
    ],
  ]);
  // commitFiles creates a fresh tree, so every write must keep the
  // branch-local hosting guard: the one already on the branch, or the one an
  // initialized ledger requires.
  if (existingGuard) {
    files.set("vercel.json", existingGuard);
  } else if (records.some((row) => row?.stage === INITIALIZED)) {
    files.set("vercel.json", Buffer.from(INITIALIZED_GUARD));
  }
  return files;
}

export function createStore(options: {
  readonly git: StoreGit;
  readonly remote: string;
  readonly branch: string;
  readonly site: string;
  readonly now?: NowFn;
  readonly message?: string;
}): Store {
  const {
    git,
    remote,
    branch,
    site,
    now = defaultNow,
    message = "Record publication state",
  } = options;

  const readEffect = Effect.fnUntraced(function*(): Effect.fn.Return<
    { readonly tip: string | null; readonly records: Array<StateRecord> },
    unknown
  > {
    const tip = yield* Effect.try({
      try: () => git.fetchBranch(remote, branch),
      catch: (error) => error,
    });
    if (!tip) return { tip: null, records: [] };
    const bytes = yield* Effect.try({
      try: () => git.showFile(tip, STATE_FILE),
      catch: (error) => error,
    });
    if (!bytes) {
      return yield* new StoreError({ message: `${branch} has no ${STATE_FILE}` });
    }
    const parsed = yield* Effect.try({
      try: () => JSON.parse(bytes.toString("utf8")) as unknown,
      catch: (error) => error,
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
    return {
      tip,
      records: state.records.map((record) => ({ ...record })),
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
      const { tip, records } = yield* readEffect();
      const decision = yield* Effect.tryPromise({
        try: () => Promise.resolve(decide(records)),
        catch: (error) => error,
      });
      const additions = Array.isArray(decision)
        ? decision
        : (decision as { readonly append?: ReadonlyArray<StateRecord> }).append || [];
      const value = Array.isArray(decision)
        ? undefined
        : (decision as { readonly value?: T }).value;
      if (additions.length === 0) {
        return { records, value, appended: [] as Array<StateRecord> };
      }
      const at = now().toISOString();
      const stamped = additions.map((record) => ({ ...record, at }));
      const next = [...records, ...stamped];
      const guard = tip
        ? yield* Effect.try({
            try: () => git.showFile(tip, "vercel.json"),
            catch: (error) => error,
          })
        : null;
      const commit = yield* Effect.try({
        try: () => git.commitFiles(stateFiles(site, next, guard), { parent: tip, message }),
        catch: (error) => error,
      });
      yield* Effect.try({
        try: () => git.pushBranch(remote, commit, branch, tip),
        catch: (error) => error,
      });
      return { records: next, value, appended: stamped };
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
