import { randomBytes } from "node:crypto";
import { Effect, Schema } from "effect";

import { BudgetError } from "./errors";
import {
  AdmissionKeySchema,
  RequestCompletionSchema,
  RevisionHexSchema,
  RunIdSchema,
  Sha256LowerSchema,
  TokenHexSchema,
} from "./request-budget";
import { runEffectSync } from "./runtime";
import type { StateRecord, Store } from "./store";

export const MAX_REPAIRS_CAP = 6;

const RepairIdentityFieldsSchema = Schema.Struct({
  admission_key: AdmissionKeySchema,
  run_id: RunIdSchema,
  revision: RevisionHexSchema,
  request_sha256: Sha256LowerSchema,
});

const RepairLimitSchema = Schema.Int.check(
  Schema.isBetween({ minimum: 1, maximum: MAX_REPAIRS_CAP }),
);

export const RepairBudgetIdentitySchema = Schema.Struct({
  admission_key: AdmissionKeySchema,
  run_id: RunIdSchema,
  revision: RevisionHexSchema,
  request_sha256: Sha256LowerSchema,
  max_repairs: RepairLimitSchema,
});

export type RepairBudgetIdentity = typeof RepairBudgetIdentitySchema["Type"];

const decodeIdentityFields = Schema.decodeUnknownEffect(RepairIdentityFieldsSchema);
const decodeLimit = Schema.decodeUnknownEffect(RepairLimitSchema);
const isCompletion = Schema.is(RequestCompletionSchema);
const isSha256Lower = Schema.is(Sha256LowerSchema);
const isToken = Schema.is(TokenHexSchema);

export interface RepairBudgetOptions {
  readonly admissionKey: string;
  readonly runId: string;
  readonly revision: string;
  readonly requestSha256: string;
  readonly maxRepairs: number;
}

export interface FinishRepairOptions extends RepairBudgetOptions {
  readonly slot: number;
  readonly token: string;
  readonly disposition: string;
  readonly retryAfterSeconds: number;
}

export interface RepairReservation {
  readonly slot: number;
  readonly max_repairs: number;
  readonly request_sha256: string;
  readonly token: string;
}

function boundedRepairIdentity(options: RepairBudgetOptions): RepairBudgetIdentity {
  return runEffectSync(
    Effect.gen(function*() {
      const fields = yield* decodeIdentityFields({
        admission_key: options.admissionKey,
        run_id: options.runId,
        revision: options.revision,
        request_sha256: options.requestSha256,
      }).pipe(
        Effect.mapError(
          () => new BudgetError({ message: "invalid repair budget identity" }),
        ),
      );
      const max_repairs = yield* decodeLimit(options.maxRepairs).pipe(
        Effect.mapError(
          () => new BudgetError({ message: "invalid repair budget limit" }),
        ),
      );
      return { ...fields, max_repairs };
    }),
  );
}

function validCompletion(disposition: unknown, delay: unknown): boolean {
  return isCompletion({ disposition, retry_after: delay });
}

export function createRepairBudget(params: {
  readonly store: Pick<Store, "append">;
  readonly requireOwner: (
    records: Array<StateRecord>,
    key: string,
    runId: string,
  ) => number;
}) {
  const { store, requireOwner } = params;

  function replay(records: Array<StateRecord>, bound: RepairBudgetIdentity) {
    const start = requireOwner(records, bound.admission_key, bound.run_id);
    if (!Number.isInteger(start) || start < 0) {
      throw new BudgetError({ message: "repair episode missing" });
    }
    let slot = 0;
    let reservation: StateRecord | null = null;
    let completion: StateRecord | null = null;
    let episodeMax: unknown = null;
    let originalResponded = false;
    let verification = false;
    for (const record of records.slice(start + 1)) {
      if (record.admission_key !== bound.admission_key) continue;
      if (record.stage === "verification_reserved") verification = true;
      if (record.stage === "request_finished") {
        originalResponded = record.disposition === "response_received";
      }
      if (
        record.stage !== "repair_reserved" &&
        record.stage !== "repair_finished"
      ) {
        continue;
      }
      if (
        record.run_id !== bound.run_id ||
        record.revision !== bound.revision
      ) {
        throw new BudgetError({ message: "repair budget identity changed" });
      }
      if (episodeMax === null) episodeMax = record.max_repairs;
      if (
        record.max_repairs !== episodeMax ||
        record.max_repairs !== bound.max_repairs
      ) {
        throw new BudgetError({ message: "repair budget limit changed" });
      }
      if (record.stage === "repair_reserved") {
        if (
          (reservation && !completion) ||
          record.slot !== slot + 1 ||
          (record.slot as number) > bound.max_repairs ||
          !isSha256Lower(record.request_sha256) ||
          !isToken(record.token)
        ) {
          throw new BudgetError({ message: "unresolved repair budget" });
        }
        slot = record.slot;
        reservation = record;
        completion = null;
        continue;
      }
      if (
        !reservation ||
        completion ||
        record.slot !== slot ||
        record.token !== reservation.token ||
        record.request_sha256 !== reservation.request_sha256 ||
        !validCompletion(record.disposition, record.retry_after) ||
        typeof record.at !== "string" ||
        !Number.isFinite(Date.parse(record.at))
      ) {
        throw new BudgetError({ message: "invalid repair completion" });
      }
      completion = record;
    }
    return { slot, reservation, completion, originalResponded, verification };
  }

  async function reserveRepair(
    options: RepairBudgetOptions,
  ): Promise<RepairReservation> {
    const bound = boundedRepairIdentity(options);
    const token = randomBytes(16).toString("hex");
    const result = await store.append<RepairReservation>((records) => {
      const state = replay(records, bound);
      if (state.verification) {
        throw new BudgetError({
          message: "repair forbidden during paid verification",
        });
      }
      if (!state.originalResponded) {
        throw new BudgetError({
          message: "repair requires a received original response",
        });
      }
      if (state.reservation && !state.completion) {
        throw new BudgetError({
          message: "repair budget held by unfinished slot",
        });
      }
      if (state.slot >= bound.max_repairs) {
        throw new BudgetError({ message: "repair budget exhausted" });
      }
      const slot = state.slot + 1;
      return {
        append: [{ stage: "repair_reserved", ...bound, slot, token }],
        value: {
          slot,
          max_repairs: bound.max_repairs,
          request_sha256: bound.request_sha256,
          token,
        },
      };
    });
    return result.value!;
  }

  async function finishRepair(
    options: FinishRepairOptions,
  ): Promise<{ readonly recorded: true }> {
    const bound = boundedRepairIdentity(options);
    if (!validCompletion(options.disposition, options.retryAfterSeconds)) {
      throw new BudgetError({ message: "invalid repair disposition" });
    }
    await store.append((records) => {
      const state = replay(records, bound);
      if (
        !state.reservation ||
        state.completion ||
        options.slot !== state.slot ||
        options.token !== state.reservation.token ||
        bound.request_sha256 !== state.reservation.request_sha256
      ) {
        throw new BudgetError({ message: "repair reservation not owned" });
      }
      return [
        {
          stage: "repair_finished",
          ...bound,
          slot: state.slot,
          token: state.reservation.token,
          disposition: options.disposition,
          retry_after: options.retryAfterSeconds,
        },
      ];
    });
    return { recorded: true };
  }

  return { reserveRepair, finishRepair };
}
