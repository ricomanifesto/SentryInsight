import { randomBytes } from "node:crypto";
import { Effect, Schema } from "effect";

import { BudgetError } from "./errors";
import { NowFn, defaultNow, runEffectSync } from "./runtime";
import type { StateRecord, Store } from "./store";

export const FINISH_STATES = [
  "not_sent",
  "retryable_rejection",
  "response_received",
  "permanent_rejection",
  "uncertain",
  "deferred_rejection",
] as const;

const RETRY_STATES = new Set<string>(["not_sent", "retryable_rejection"]);

export const FinishDispositionSchema = Schema.Literals(FINISH_STATES);
export type FinishDisposition = typeof FinishDispositionSchema["Type"];

export const AdmissionKeySchema = Schema.String.check(
  Schema.isPattern(/^(?:run:[0-9]+|digest:[a-f0-9]{40})$/),
);
export const RunIdSchema = Schema.String.check(Schema.isPattern(/^[0-9]{1,20}$/));
export const RevisionHexSchema = Schema.String.check(Schema.isPattern(/^[a-f0-9]{40}$/));
export const Sha256LowerSchema = Schema.String.check(Schema.isPattern(/^[a-f0-9]{64}$/));
export const TokenHexSchema = Schema.String.check(Schema.isPattern(/^[a-f0-9]{32}$/));

export const RequestBudgetIdentitySchema = Schema.Struct({
  admission_key: AdmissionKeySchema,
  run_id: RunIdSchema,
  revision: RevisionHexSchema,
  request_sha256: Sha256LowerSchema,
  limit: Schema.Int.check(Schema.isBetween({ minimum: 1, maximum: 3 })),
});

export const RequestCompletionSchema = Schema.Struct({
  disposition: FinishDispositionSchema,
  retry_after: Schema.Finite.check(Schema.isBetween({ minimum: 0, maximum: 30 })),
});

export type RequestBudgetIdentity = typeof RequestBudgetIdentitySchema["Type"];

const decodeIdentity = Schema.decodeUnknownEffect(RequestBudgetIdentitySchema);
const isCompletion = Schema.is(RequestCompletionSchema);
const isToken = Schema.is(TokenHexSchema);

export interface RequestBudgetOptions {
  readonly admissionKey: string;
  readonly runId: string;
  readonly revision: string;
  readonly requestSha256: string;
  readonly limit: number;
}

export interface FinishRequestOptions extends RequestBudgetOptions {
  readonly attempt: number;
  readonly token: string;
  readonly disposition: string;
  readonly retryAfterSeconds: number;
}

export interface RequestReservation {
  readonly attempt: number;
  readonly limit: number;
  readonly request_sha256: string;
  readonly token: string;
}

function boundedIdentity(options: RequestBudgetOptions): RequestBudgetIdentity {
  return runEffectSync(
    decodeIdentity({
      admission_key: options.admissionKey,
      run_id: options.runId,
      revision: options.revision,
      request_sha256: options.requestSha256,
      limit: options.limit,
    }).pipe(
      Effect.mapError(
        () => new BudgetError({ message: "invalid request budget identity" }),
      ),
    ),
  );
}

function validCompletion(disposition: unknown, delay: unknown): boolean {
  return isCompletion({ disposition, retry_after: delay });
}

export function createRequestBudget(params: {
  readonly store: Pick<Store, "append">;
  readonly requireOwner: (
    records: Array<StateRecord>,
    key: string,
    runId: string,
  ) => number;
  readonly now?: NowFn;
}) {
  const { store, requireOwner, now = defaultNow } = params;

  function replay(records: Array<StateRecord>, bound: RequestBudgetIdentity) {
    // The admission owner supplies the actual admitted-record boundary. An
    // invoked marker or a restarted caller is never a new request episode.
    const start = requireOwner(records, bound.admission_key, bound.run_id);
    if (!Number.isInteger(start) || start < 0) {
      throw new BudgetError({ message: "request episode missing" });
    }
    let attempt = 0;
    let reservation: StateRecord | null = null;
    let completion: StateRecord | null = null;
    for (const record of records.slice(start + 1)) {
      if (
        record.admission_key !== bound.admission_key ||
        (record.stage !== "request_reserved" && record.stage !== "request_finished")
      ) {
        continue;
      }
      for (const name of Object.keys(bound) as Array<keyof RequestBudgetIdentity>) {
        if (record[name] !== bound[name]) {
          throw new BudgetError({ message: "request budget identity changed" });
        }
      }
      if (record.stage === "request_reserved") {
        const previousAllowsRetry =
          !reservation ||
          (completion !== null &&
            typeof completion.disposition === "string" &&
            RETRY_STATES.has(completion.disposition));
        if (
          !previousAllowsRetry ||
          record.attempt !== attempt + 1 ||
          (record.attempt as number) > bound.limit ||
          !isToken(record.token)
        ) {
          throw new BudgetError({ message: "unresolved request budget" });
        }
        attempt = record.attempt;
        reservation = record;
        completion = null;
        continue;
      }
      if (
        !reservation ||
        completion ||
        record.attempt !== attempt ||
        record.token !== reservation.token ||
        !validCompletion(record.disposition, record.retry_after) ||
        typeof record.at !== "string" ||
        !Number.isFinite(Date.parse(record.at))
      ) {
        throw new BudgetError({ message: "invalid request completion" });
      }
      completion = record;
    }
    return { attempt, reservation, completion };
  }

  async function reserveRequest(
    options: RequestBudgetOptions,
  ): Promise<RequestReservation> {
    const bound = boundedIdentity(options);
    const token = randomBytes(16).toString("hex");
    const result = await store.append<RequestReservation>((records) => {
      const state = replay(records, bound);
      if (
        state.attempt >= bound.limit ||
        (state.reservation &&
          (!state.completion ||
            typeof state.completion.disposition !== "string" ||
            !RETRY_STATES.has(state.completion.disposition)))
      ) {
        throw new BudgetError({ message: "request budget held or exhausted" });
      }
      if (state.completion) {
        const availableAt =
          Date.parse(state.completion.at as string) +
          (state.completion.retry_after as number) * 1000;
        if (now().getTime() < availableAt) {
          throw new BudgetError({ message: "request retry delay not elapsed" });
        }
      }
      const attempt = state.attempt + 1;
      return {
        append: [{ stage: "request_reserved", ...bound, attempt, token }],
        value: {
          attempt,
          limit: bound.limit,
          request_sha256: bound.request_sha256,
          token,
        },
      };
    });
    return result.value!;
  }

  async function finishRequest(
    options: FinishRequestOptions,
  ): Promise<{ readonly recorded: true }> {
    const bound = boundedIdentity(options);
    if (!validCompletion(options.disposition, options.retryAfterSeconds)) {
      throw new BudgetError({ message: "invalid request disposition" });
    }
    await store.append((records) => {
      const state = replay(records, bound);
      if (
        !state.reservation ||
        state.completion ||
        options.attempt !== state.attempt ||
        options.token !== state.reservation.token
      ) {
        throw new BudgetError({ message: "request reservation not owned" });
      }
      return [
        {
          stage: "request_finished",
          ...bound,
          attempt: state.attempt,
          token: state.reservation.token,
          disposition: options.disposition,
          retry_after: options.retryAfterSeconds,
        },
      ];
    });
    return { recorded: true };
  }

  return { reserveRequest, finishRequest };
}
